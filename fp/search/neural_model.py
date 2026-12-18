"""The only model interface: conditional joint priors and side-one values."""

from dataclasses import dataclass, replace
import numpy as np
import torch
import vgc_engine as ve
from vgc_trainer.canonical import Framed, bare, relabel_actions_np
from vgc_trainer.model import load_policy, obs_compatible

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
        optional = _tensor(legal.all(2)[rows, actions], dev)
        chosen = replace(st, move_h=st.move_h[r])
        mg = net.gimmick_logit(chosen, slot, a, mega[r]).float().sigmoid()
        factor = torch.where(_tensor(flags, dev).bool(), mg, 1 - mg)
        p = torch.where(optional, p * factor, p)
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


class Evaluator:
    def __init__(self, checkpoint, precision="fp32", threads=4, device="cpu"):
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
        self.policy = load_policy(ck, torch.device(self.device)).eval()
        net = bare(self.policy)
        if net.needs_calc or not hasattr(net, "condition"):
            raise ValueError("requires a conditional policy without computed inputs")
        net.encoder = SearchEncoder(net.encoder, precision).eval()
        self.bring = torch.arange(4, device=self.device)[None, :]

    def encode(self, field, ids, features, history):
        # Relabel on the host alongside the engine's legal pairs. Send the
        # entire batch through the encoder and value head in one forward.
        inputs = [torch.from_numpy(x) for x in (field, ids, features, history)]
        fr = Framed(self.policy, (*inputs, self.bring.expand(len(field), -1)))
        batch = fr.inputs
        if self.device != "cpu":
            batch = [x.to(self.device, non_blocking=True) for x in batch]
        st = fr.net.encode(*batch)
        # Retain only the inputs to the two policy heads. The full encoded
        # state also contains training outputs and references to larger tensors.
        return zip(
            st.value,
            st.ctx,
            st.move_h,
            st.tgt_h,
            st.bench_h,
            fr.own.numpy(),
            fr.foe.numpy(),
        )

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
    """Cache encoded observations for one decision. Rescore the exact mask on demand."""

    def __init__(self, model):
        self.model = model
        self.entries = {}
        self.hits = 0
        self.encoder_batches = 0
        self.encoded_states = 0
        self.max_encoder_batch = 0

    @torch.inference_mode()
    def __call__(self, field, ids, features, history, actions, players):
        n = len(players)
        arrays = (
            field.reshape(n, ve.FIELD_FEATURES),
            ids.reshape(n, ve.MON_TOKENS, ve.MON_IDS),
            features.reshape(n, ve.MON_TOKENS, ve.MON_FEATURES),
            history.reshape(n, ve.HISTORY_LEN, ve.EVENT_FIELDS),
        )
        keys = [(p, *(a[i].tobytes() for a in arrays)) for i, p in enumerate(players)]
        missing = {}
        for i, key in enumerate(keys):
            if key not in self.entries:
                missing.setdefault(key, i)
        self.hits += n - len(missing)
        if missing:
            self.encoder_batches += 1
            self.encoded_states += len(missing)
            self.max_encoder_batch = max(self.max_encoder_batch, len(missing))
            if len(missing) < n:
                indices = list(missing.values())
                arrays = [a[indices] for a in arrays]
            self.entries.update(zip(missing, self.model.encode(*arrays)))
        found = [self.entries[k] for k in keys]
        # Tensor views retain their batches. Evict in groups to free storage.
        if len(self.entries) > 4096:
            self.entries.clear()
        # Cached features and values stay on the model device. Only copy
        # the finished batch of scalar predictions back to the Rust caller.
        values = torch.stack([row[0] for row in found])
        if not len(actions):
            return values.cpu().numpy()
        choices = actions.reshape(-1, 5).astype(np.int64)
        rows, inverse = np.unique(choices[:, 0], return_inverse=True)
        choices[:, 0] = inverse
        _, ctx, move, target, bench, own, foe = zip(*(found[i] for i in rows))
        state = PolicyInputs(*(torch.stack(t) for t in (ctx, move, target, bench)))
        if any(own) or any(foe):
            commands = choices[:, 1:].reshape(-1, 2, 2)
            commands[:] = relabel_actions_np(
                commands, np.asarray(own)[inverse], np.asarray(foe)[inverse]
            )
        priors = joint_probabilities(bare(self.model.policy), state, choices)
        return torch.cat((values, priors)).cpu().numpy()
