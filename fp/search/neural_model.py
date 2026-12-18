"""The only model interface: conditional joint priors and side-one values."""

from dataclasses import replace
import numpy as np
import torch
import vgc_engine as ve
from vgc_trainer.canonical import Framed, bare, relabel_actions_np
from vgc_trainer.model import load_policy, obs_compatible


def _slot_probs(net, st, slot, logits, mega, rows, actions, flags):
    """Normalize over the exact legal choices of each (possibly conditional) row."""
    dev = logits.device
    legal = np.zeros((len(logits), ve.SLOT_ACTIONS, 2), dtype=bool)
    legal[rows, actions, flags] = True
    mask = torch.as_tensor(legal.any(2), device=dev)
    prob = logits.float().masked_fill(~mask, -torch.inf)
    prob = torch.softmax(prob.masked_fill(~mask.any(1, keepdim=True), 0), 1)
    r, a = (torch.as_tensor(x, device=dev) for x in (rows, actions))
    p = prob[r, a]
    # Mega is a conditional Bernoulli, not a separate unnormalized move.
    if flags.any():
        optional = torch.as_tensor(legal.all(2)[rows, actions], device=dev)
        chosen = replace(st, move_h=st.move_h[r])
        mg = net.gimmick_logit(chosen, slot, a, mega[r]).float().sigmoid()
        factor = torch.where(torch.as_tensor(flags, device=dev).bool(), mg, 1 - mg)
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
    idx = torch.as_tensor(src, device=dev)
    expanded = replace(
        st,
        **{
            name: getattr(st, name).index_select(0, idx)
            for name in ("ctx", "move_h", "tgt_h", "bench_h")
        },
    )
    cond = net.condition(
        expanded,
        torch.as_tensor(a[first], device=dev),
        torch.as_tensor(ma[first], device=dev),
    )
    if dev.type == "cpu" and len(first) > 8:
        logits, mega = _conditional_logits(net, expanded, cond, inverse, b)
    else:
        logits, mega = net.slot_logits(expanded, 1, cond)
    pb = _slot_probs(net, expanded, 1, logits, mega, inverse, b, mb)
    return pa[torch.as_tensor(inverse, device=dev)] * pb


def _canonical_actions(features, choices):
    # Mirror canonical.flips on the CPU to avoid a GPU synchronization for masks.
    active = features[:, :, 2:4] > 0.5

    def flip(half):
        idx = np.where(half, np.arange(6)[None, :, None], 6).min(axis=1)
        return idx[:, 1] < idx[:, 0]

    rows = choices[:, 0]
    commands = relabel_actions_np(
        choices[:, 1:].reshape(-1, 2, 2),
        flip(active[:, :6])[rows],
        flip(active[:, 6:])[rows],
    )
    return np.column_stack((rows, commands.reshape(-1, 4)))


class BF16Encoder(torch.nn.Module):
    """Only transform encoder weights and activations. Keep heads in FP32."""

    def __init__(self, encoder):
        super().__init__()
        self.encoder = encoder.bfloat16()

    def forward(self, x):
        return self.encoder(x.bfloat16()).float()


class Evaluator:
    def __init__(self, checkpoint, precision="fp32", threads=4):
        if precision not in ("fp32", "bf16") or threads < 1:
            raise ValueError("expected fp32 or bf16 and a positive thread count")
        torch.set_num_threads(threads)
        ck = torch.load(checkpoint, map_location="cpu", weights_only=True)
        if not obs_compatible(ck["meta"].get("obs_version"), ve.OBS_VERSION):
            raise ValueError("incompatible model observation version")
        self.policy = load_policy(ck, torch.device("cpu")).eval()
        net = bare(self.policy)
        if net.needs_calc or not hasattr(net, "condition"):
            raise ValueError("requires a conditional policy without computed inputs")
        if precision == "bf16":
            net.encoder = BF16Encoder(net.encoder).eval()
        self.bring = torch.arange(4)[None, :]

    @torch.inference_mode()
    def __call__(self, field, ids, features, history, actions, players):
        arrays = (
            field.reshape(-1, ve.FIELD_FEATURES),
            ids.reshape(-1, ve.MON_TOKENS, ve.MON_IDS),
            features.reshape(-1, ve.MON_TOKENS, ve.MON_FEATURES),
            history.reshape(-1, ve.HISTORY_LEN, ve.EVENT_FIELDS),
        )
        choices = actions.reshape(-1, 5)
        tensors = [torch.from_numpy(x) for x in arrays]
        fr = Framed(self.policy, (*tensors, self.bring.expand(len(players), -1)))
        if not len(choices):
            return fr.net.values(*fr.inputs).float().contiguous().numpy()
        if fr.on:
            choices = _canonical_actions(arrays[2], choices)
        state = fr.net.encode(*fr.inputs)
        priors = joint_probabilities(
            fr.net, state, choices.astype(np.int64, copy=False)
        )
        return torch.cat((state.value, priors)).float().contiguous().numpy()


class InferenceCache:
    """Exact, per-decision cache including the full observation and ordered legal mask."""

    def __init__(self, evaluate):
        self.evaluate = evaluate
        self.entries = {}
        self.hits = 0

    def __call__(self, field, ids, features, history, actions, players):
        n = len(players)
        arrays = [a.reshape(n, -1) for a in (field, ids, features, history)]
        choices = actions.reshape(-1, 5)
        ends = np.r_[0, np.bincount(choices[:, 0], minlength=n).cumsum()]
        keys, missing = [], {}
        for i in range(n):
            key = (
                players[i],
                *(a[i].tobytes() for a in arrays),
                choices[ends[i] : ends[i + 1], 1:].tobytes(),
            )
            keys.append(key)
            if key not in self.entries:
                missing.setdefault(key, i)
        self.hits += n - len(missing)
        if missing:
            indices = list(missing.values())
            if len(missing) == n:
                result = self.evaluate(field, ids, features, history, actions, players)
            else:
                blocks = []
                for j, i in enumerate(indices):
                    block = choices[ends[i] : ends[i + 1]].copy()
                    block[:, 0] = j
                    blocks.append(block)
                result = self.evaluate(
                    *(a[indices] for a in arrays),
                    np.concatenate(blocks),
                    players[indices],
                )
            offset = len(indices)
            for j, (key, i) in enumerate(missing.items()):
                end = offset + ends[i + 1] - ends[i]
                self.entries[key] = (result[j], result[offset:end].copy())
                offset = end
        values, priors = zip(*(self.entries[k] for k in keys))
        if len(self.entries) > 4096:
            self.entries.clear()
        return np.concatenate((np.asarray(values), *priors))
