"""The only model interface: conditional joint priors and side-one values."""

from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
import numpy as np
import torch
import vgc_engine as ve
from vgc_trainer.canonical import Framed, bare, relabel_actions_np
from vgc_trainer.model import load_policy, obs_compatible

from config import NeuralSearchOptions

PRECISIONS = {"fp32": torch.float32, "bf16": torch.bfloat16, "fp16": torch.float16}


def resolve_device(device, precision):
    if device not in ("auto", "cpu", "mps") or precision not in PRECISIONS:
        raise ValueError("unknown neural device or precision")
    if device == "cpu":
        return "cpu"
    reason = None
    if not torch.backends.mps.is_available():
        reason = "MPS is unavailable in this PyTorch installation"
    elif precision == "bf16" and not torch.backends.mps.is_macos_or_newer(14, 0):
        reason = "MPS BF16 requires macOS 14 or newer"
    if reason is None:
        return "mps"
    if device == "mps":
        raise RuntimeError(f"{reason}. Use --neural-device cpu or auto.")
    return "cpu"


def _tensor(array, device):
    # Enqueue each input without waiting for the preceding Metal kernels.
    return torch.from_numpy(array).to(device=device, non_blocking=True)


def _slot_probs(net, st, slot, logits, mega, rows, actions, flags):
    """Normalize over the exact legal choices of each (possibly conditional) row."""
    dev = logits.device
    legal = np.zeros((len(logits), ve.SLOT_ACTIONS, 2), dtype=bool)
    legal[rows, actions, flags] = True
    mask = _tensor(legal.any(2), dev)
    prob = logits.float().masked_fill(~mask, -torch.inf)
    prob = torch.softmax(prob.masked_fill(~mask.any(1, keepdim=True), 0), 1)
    r, a = (_tensor(x, dev) for x in (rows, actions))
    p = prob[r, a]
    # Mega is a conditional Bernoulli, not a separate unnormalized move.
    if flags.any():
        # Compute one sigmoid per optional Mega, shared by both variants.
        # Forced commands and switches need no extra policy input tensors.
        optional = legal.all(2)
        rr, aa = np.nonzero(optional)
        if len(rr):
            index = np.zeros(optional.shape, dtype=np.int64)
            index[rr, aa] = np.arange(1, len(rr) + 1)
            ri, ai = (_tensor(x, dev) for x in (rr, aa))
            chosen = replace(st, move_h=st.move_h.index_select(0, ri))
            mg = net.gimmick_logit(chosen, slot, ai, mega[ri]).float().sigmoid()
            factors = torch.cat((mg.new_ones(1), mg, 1 - mg))
            idx = index[rows, actions]
            idx += ((idx > 0) & (flags == 0)) * len(rr)
            p = p * factors[_tensor(idx, dev)]
    return p


def _conditional_logits(net, st, cond, rows, actions):
    """Sparse CPU version of slot_logits for the many slot B conditionals."""
    c = st.ctx[:, 1] + cond
    logits = c.new_zeros((len(c), ve.SLOT_ACTIONS))
    # Mega choices share the same action logit. Compute each legal target once.
    legal = np.zeros(logits.shape, dtype=bool)
    legal[rows, actions] = True
    r, a = map(torch.from_numpy, np.nonzero(legal[:, : ve.SWITCH_BASE]))
    if len(r):
        h = net.head_ctx(c)[r] + st.move_h[r, 1, a // 4] + st.tgt_h[r, 1, a % 4]
        logits[r, a] = net.move_out(h).squeeze(-1)
    r, a = map(torch.from_numpy, np.nonzero(legal[:, ve.SWITCH_BASE : ve.PASS_ACTION]))
    if len(r):
        logits[r, ve.SWITCH_BASE + a] = net.sw_out(
            net.sw_ctx(c)[r] + st.bench_h[r, a]
        ).squeeze(-1)
    misc = net.misc(c)
    logits[:, ve.PASS_ACTION] = misc[:, 0]
    return logits, misc[:, 1]


def joint_probabilities(net, st, choices):
    """Score P(A) P(B|A) with one slot B forward per distinct slot A command."""
    row, a, ma, b, mb = choices.T
    _, first, inverse = np.unique(
        (row * ve.SLOT_ACTIONS + a) * 2 + ma, return_index=True, return_inverse=True
    )
    inverse = inverse.reshape(-1)
    src = row[first]
    logits, mega = net.slot_logits(st, 0)
    pa = _slot_probs(net, st, 0, logits, mega, src, a[first], ma[first])
    dev = logits.device
    idx = _tensor(src, dev)
    expanded = replace(
        st,
        **{
            name: getattr(st, name).index_select(0, idx)
            for name in ("ctx", "move_h", "tgt_h", "bench_h")
        },
    )
    cond = net.condition(
        expanded,
        _tensor(a[first], dev),
        _tensor(ma[first], dev),
    )
    if dev.type == "cpu" and len(first) > 8:
        logits, mega = _conditional_logits(net, expanded, cond, inverse, b)
    else:
        logits, mega = net.slot_logits(expanded, 1, cond)
    pb = _slot_probs(net, expanded, 1, logits, mega, inverse, b, mb)
    return pa[_tensor(inverse, dev)] * pb


class SearchEncoder(torch.nn.Module):
    """Inference for PolicyNet's pre-norm transformer with FP32 output heads."""

    def __init__(self, encoder, precision):
        super().__init__()
        if encoder.norm is not None or not encoder.layers[-1].norm_first:
            raise ValueError("expected PolicyNet's pre-norm encoder")
        self.layers = encoder.layers[:-1]
        self.last = encoder.layers[-1]
        self.dtype = PRECISIONS[precision]
        self.to(dtype=self.dtype)

    def forward(self, x):
        x = x.to(self.dtype)
        for layer in self.layers:
            x = layer(x)
        # Every token still attends to the complete history. After the last
        # attention, only the field and roster tokens feed the model heads.
        keep = 1 + ve.MON_TOKENS
        layer = self.last
        z = layer.norm1(x)
        attended = layer.self_attn(z, z, z, need_weights=False)[0]
        x = x[:, :keep] + attended[:, :keep]
        ff = layer.linear2(layer.activation(layer.linear1(layer.norm2(x))))
        return (x + ff).float()


@torch.no_grad()
def cache_move_vectors(net):
    """Freeze the checkpoint's move embeddings and dex projections together."""
    table = net.move_vec(torch.arange(ve.MOVE_VOCAB, device=net.move.weight.device))

    def lookup(ids):
        return torch.nn.functional.embedding(ids.clamp(0, ve.MOVE_VOCAB - 1), table)

    # Both roster and history encoding call this method on the local model.
    net.move_vec = lookup


class Evaluator:
    def __init__(
        self,
        checkpoint,
        precision="fp32",
        threads=4,
        device="cpu",
        *,
        options=NeuralSearchOptions(),
    ):
        self.search_options = options
        self.checkpoint = checkpoint
        self.threads = threads
        self._human_model = None
        self.device = resolve_device(device, precision)
        self.precision = precision
        self.batch_size = 32
        self.batch_rates = {}
        if threads < 1:
            raise ValueError("expected a positive thread count")
        torch.set_num_threads(threads)
        ck = torch.load(checkpoint, map_location="cpu", weights_only=True)
        if not obs_compatible(ck["meta"].get("obs_version"), ve.OBS_VERSION):
            raise ValueError("incompatible model observation version")
        # The trainer silently initializes missing ability rows at random.
        if ck["model"]["ability.weight"].shape[0] != ve.ABILITY_VOCAB:
            raise ValueError(
                "Checkpoint ability vocabulary does not match openVGCengine. "
                "Use ckpt_87000.pt with v0.3.6."
            )
        self.policy = load_policy(ck, torch.device(self.device)).eval()
        net = bare(self.policy)
        if net.needs_calc or not hasattr(net, "condition"):
            raise ValueError("requires a conditional policy without computed inputs")
        cache_move_vectors(net)
        net.encoder = SearchEncoder(net.encoder, precision).eval()
        self.bring = torch.arange(4, device=self.device)[None, :]

    def load_human_model(self):
        if self._human_model is None:
            path = self.search_options.human_checkpoint or Path(
                self.checkpoint
            ).with_name("reply_policy.pt")
            if not Path(path).is_file():
                raise FileNotFoundError(
                    f"Missing human reply policy at {path}. Set --neural-human-checkpoint "
                    "to reply_policy.pt from openVGCengine v0.3.7 or set "
                    "--neural-root-opp-human-weight 0 to disable it."
                )
            self._human_model = Evaluator(
                path, self.precision, self.threads, self.device
            )
        return self._human_model

    def encode(self, field, ids, features, history):
        # Relabel on the host alongside the engine's legal pairs. Send the
        # entire batch through the encoder and value head in one forward.
        inputs = [torch.from_numpy(x) for x in (field, ids, features, history)]
        fr = Framed(self.policy, (*inputs, self.bring.expand(len(field), -1)))
        batch = fr.inputs
        if self.device != "cpu":
            batch = [x.to(self.device, non_blocking=True) for x in batch]
        st = fr.net.encode(*batch)
        return st, fr.own.numpy(), fr.foe.numpy()

    def __call__(self, *args):
        return InferenceCache(self)(*args)


@dataclass
class PolicyInputs:
    ctx: torch.Tensor
    move_h: torch.Tensor
    tgt_h: torch.Tensor
    bench_h: torch.Tensor
    calc_mt: None = None


class InferenceCache:
    """Exact LRU for one decision. Each slot owns its storage on the model device."""

    def __init__(self, model, capacity=None):
        if capacity is None:
            capacity = model.search_options.cache_size
        if capacity < 1:
            raise ValueError("cache size must be positive")
        self.model = model
        self.capacity = capacity
        self.entries = OrderedDict()
        self.flips = np.empty((capacity, 2), dtype=bool)
        self.bank = None
        self.hits = self.evictions = 0
        self.encoder_batches = self.encoded_states = self.max_encoder_batch = 0

    def _insert(self, missing, arrays):
        count = len(missing)
        self.encoder_batches += 1
        self.encoded_states += count
        self.max_encoder_batch = max(self.max_encoder_batch, count)
        if count < len(arrays[0]):
            indices = list(missing.values())
            arrays = [a[indices] for a in arrays]
        state, own, foe = self.model.encode(*arrays)
        tensors = (state.value, state.ctx, state.move_h, state.tgt_h, state.bench_h)
        if self.bank is None:
            self.bank = [t.new_empty((self.capacity, *t.shape[1:])) for t in tensors]
        start = len(self.entries)
        slots = np.empty(count, dtype=np.int64)
        for i, key in enumerate(missing):
            if len(self.entries) == self.capacity:
                _, slot = self.entries.popitem(last=False)
                self.evictions += 1
            else:
                slot = len(self.entries)
            self.entries[key] = slots[i] = slot
        self.flips[slots, 0] = own
        self.flips[slots, 1] = foe
        # Store rows in bounded buffers. Retaining individual views would
        # pin whole old GPU batches for as long as one popular row survives.
        if start + count <= self.capacity:
            for dest, src in zip(self.bank, tensors):
                dest.narrow(0, start, count).copy_(src)
        else:
            idx = _tensor(slots, self.model.device)
            for dest, src in zip(self.bank, tensors):
                dest.index_copy_(0, idx, src)

    def _rank(self, choices, slots):
        rows, inverse = np.unique(choices[:, 0], return_inverse=True)
        choices[:, 0] = inverse
        selected = slots[rows]
        idx = _tensor(selected, self.model.device)
        state = PolicyInputs(*(t.index_select(0, idx) for t in self.bank[1:]))
        own, foe = self.flips[selected].T
        if own.any() or foe.any():
            commands = choices[:, 1:].reshape(-1, 2, 2)
            commands[:] = relabel_actions_np(commands, own[inverse], foe[inverse])
        return joint_probabilities(bare(self.model.policy), state, choices)

    @torch.inference_mode()
    def __call__(self, field, ids, features, history, actions, players):
        n = len(players)
        arrays = (
            field.reshape(n, ve.FIELD_FEATURES),
            ids.reshape(n, ve.MON_TOKENS, ve.MON_IDS),
            features.reshape(n, ve.MON_TOKENS, ve.MON_FEATURES),
            history.reshape(n, ve.HISTORY_LEN, ve.EVENT_FIELDS),
        )
        if n > self.capacity:
            # Tiny benchmark caches can hold fewer observations than a
            # ranking batch. Keep every row's legal choices together.
            choices = actions.reshape(-1, 5)
            output = np.empty(n + len(choices), dtype=np.float32)
            for start in range(0, n, self.capacity):
                stop = min(n, start + self.capacity)
                mask = (choices[:, 0] >= start) & (choices[:, 0] < stop)
                part = choices[mask]
                part[:, 0] -= start
                result = self(
                    *(a[start:stop] for a in arrays), part, players[start:stop]
                )
                output[start:stop] = result[: stop - start]
                output[n:][mask] = result[stop - start :]
            return output
        keys = [(p, *(a[i].tobytes() for a in arrays)) for i, p in enumerate(players)]
        missing = {}
        # Protect all hits from eviction until every miss is installed.
        for i, key in enumerate(keys):
            if key in self.entries:
                self.entries.move_to_end(key)
            else:
                missing.setdefault(key, i)
        self.hits += n - len(missing)
        if missing:
            self._insert(missing, arrays)
        slots = np.fromiter(
            map(self.entries.__getitem__, keys), dtype=np.int64, count=n
        )
        values = self.bank[0].index_select(0, _tensor(slots, self.model.device))
        if not len(actions):
            return values.cpu().numpy()
        choices = actions.reshape(-1, 5).astype(np.int64)
        # One row can expand into hundreds of move pairs. Limit temporary
        # policy tensors without splitting a row's normalization or the encoder.
        cuts = np.flatnonzero(np.diff(choices[:, 0] // 64)) + 1
        priors = [self._rank(part, slots) for part in np.split(choices, cuts)]
        return torch.cat((values, *priors)).cpu().numpy()


def with_human_ranking(cache, human_model, weight):
    """Blend only the opponent priors in the native search's first (root) batch."""
    root = True

    def predict(*args):
        nonlocal root
        scores = cache(*args)
        if not root:
            return scores
        root = False
        # World::root_batch emits one public row, then only opponents with
        # multiple legal replies. A forced player decision skips search entirely.
        actions, players = args[-2:]
        n = len(players)
        if n == 1:
            return scores
        # Grouped action rows reference their observation in the first column.
        # Drop the public row and renumber the others for one small inference.
        pairs = actions.reshape(-1, 5)
        start = np.searchsorted(pairs[:, 0], 1)
        replies = pairs[start:].copy()
        replies[:, 0] -= 1
        inputs = [x.reshape(n, -1)[1:].reshape(-1) for x in args[:4]]
        human = InferenceCache(human_model, capacity=n - 1)
        probs = human(*inputs, replies.reshape(-1), players[1:])[n - 1 :]
        # InferenceCache returns fresh values followed by legal pair probabilities.
        # Keep all values and our policy exactly as returned by the main model.
        scores[n + start :] = (1 - weight) * scores[n + start :] + weight * probs
        return scores

    return predict
