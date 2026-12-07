"""GATv2 edge classifier on PaySim, PyTorch only (native scatter ops, no torch-geometric).

Nodes are accounts, edges are earlier transactions. A transaction in step s is scored on a graph
made of the transactions of steps s-W..s-1 (W = 5 by default); nothing of step s or later is used.
Only the two-hop neighbourhood of the scored accounts is materialised, which is exactly what two
GATv2 layers can see.
"""

import copy
import time

import numpy as np
import torch
from sklearn.metrics import average_precision_score
from torch import nn
from torch.nn import functional as F

from .data import TYPES

N_TYPES = len(TYPES)
NODE_DIM = 6 + 2 * N_TYPES
TX_DIM = 2 + N_TYPES
LOG_SCALE = 0.2


class Layer(nn.Module):
    def __init__(self, in_dim, out_dim, heads):
        super().__init__()
        self.heads, self.out_dim = heads, out_dim
        self.source = nn.Linear(in_dim, heads * out_dim, bias=False)
        self.target = nn.Linear(in_dim, heads * out_dim, bias=False)
        self.attention = nn.Parameter(torch.empty(1, heads, out_dim))
        self.bias = nn.Parameter(torch.zeros(heads * out_dim))
        gain = 2**0.5
        nn.init.xavier_uniform_(self.source.weight, gain=gain)
        nn.init.xavier_uniform_(self.target.weight, gain=gain)
        nn.init.xavier_uniform_(self.attention, gain=gain)

    def forward(self, x, edge_index, dropout, training):
        n, h = x.shape[0], self.heads
        loops = torch.arange(n, device=x.device)
        src = torch.cat((edge_index[0], loops))
        dst = torch.cat((edge_index[1], loops))
        s = self.source(x).view(n, h, self.out_dim)
        t = self.target(x).view(n, h, self.out_dim)
        logits = (F.leaky_relu(s[src] + t[dst], 0.2) * self.attention).sum(-1)
        index = dst[:, None].expand(-1, h)
        top = torch.full((n, h), -torch.inf, dtype=logits.dtype)
        top.scatter_reduce_(0, index, logits.detach(), reduce="amax", include_self=True)
        weights = torch.exp(logits - top[dst])
        norm = torch.zeros((n, h), dtype=logits.dtype).index_add_(0, dst, weights)
        alpha = F.dropout(weights / norm[dst].clamp_min(1e-30), p=dropout, training=training)
        out = torch.zeros((n, h, self.out_dim), dtype=x.dtype).index_add_(
            0, dst, s[src] * alpha.unsqueeze(-1)
        )
        return out.reshape(n, h * self.out_dim) + self.bias


class TransactionGATv2(nn.Module):
    def __init__(self, hidden=32, heads=4, dropout=0.2):
        super().__init__()
        self.dropout = dropout
        self.conv1 = Layer(NODE_DIM, hidden // heads, heads)
        self.conv2 = Layer(hidden, hidden // heads, heads)
        self.head = nn.Sequential(
            nn.Linear(2 * hidden + TX_DIM, hidden),
            nn.ELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden, 1),
        )

    def forward(self, x, edge_index, target_edges, tx):
        h = F.elu(self.conv1(x, edge_index, self.dropout, self.training))
        h = F.dropout(h, p=self.dropout, training=self.training)
        h = F.elu(self.conv2(h, edge_index, self.dropout, self.training))
        h = F.dropout(h, p=self.dropout, training=self.training)
        z = torch.cat((h[target_edges[0]], h[target_edges[1]], tx), dim=1)
        return self.head(z).squeeze(1)


class Graph:
    """Per-step causal contexts over a PaySim Dataset."""

    def __init__(self, data, window=5):
        self.d, self.window = data, window
        self.order = np.argsort(data.step, kind="stable")
        self.sorted_step = data.step[self.order]
        self.starts = np.searchsorted(self.sorted_step, np.arange(int(data.step.max()) + 2))

    def rows_of_step(self, step):
        return self.order[self.starts[step] : self.starts[step + 1]]

    def context(self, step, targets):
        d = self.d
        lo = max(step - self.window, 1)
        hist = self.order[self.starts[lo] : self.starts[step]]
        hs, hd, ha, ht = d.src[hist], d.dst[hist], d.amount[hist], d.type_id[hist]
        ts, td = d.src[targets], d.dst[targets]
        seeds = np.unique(np.concatenate([ts, td]))
        near = np.isin(hs, seeds) | np.isin(hd, seeds)
        ring1 = np.unique(np.concatenate([seeds, hs[near], hd[near]]))
        keep = np.isin(hs, ring1) | np.isin(hd, ring1)
        es, ed = hs[keep], hd[keep]
        nodes = np.unique(np.concatenate([ring1, es, ed]))
        feats = self._node_features(nodes, hs, hd, ha, ht)

        def li(values):
            return np.searchsorted(nodes, values)

        pairs = np.unique(
            np.concatenate([np.column_stack((li(es), li(ed))), np.column_stack((li(ed), li(es)))]),
            axis=0,
        )
        edge_index = (
            torch.from_numpy(pairs.T.astype(np.int64))
            if len(pairs)
            else torch.empty((2, 0), dtype=torch.long)
        )
        tx = np.zeros((len(targets), TX_DIM), dtype=np.float32)
        tx[:, 0] = np.log1p(d.amount[targets]) * LOG_SCALE
        tx[:, 1] = d.step[targets] / 744.0
        tx[np.arange(len(targets)), 2 + d.type_id[targets]] = 1.0
        target_edges = torch.from_numpy(np.vstack((li(ts), li(td))).astype(np.int64))
        return torch.from_numpy(feats), edge_index, target_edges, torch.from_numpy(tx)

    @staticmethod
    def _node_features(nodes, hs, hd, ha, ht):
        n = len(nodes)
        out = np.zeros((n, NODE_DIM), dtype=np.float32)
        if len(hs) == 0:
            return out
        s, t = np.searchsorted(nodes, hs), np.searchsorted(nodes, hd)

        def counts(index, ok, weights=None):
            return np.bincount(
                index[ok], weights=None if weights is None else weights[ok], minlength=n
            )

        # a history row feeds a node feature only through an endpoint that is inside the subgraph
        sin = (s < n) & (nodes[np.minimum(s, n - 1)] == hs)
        din = (t < n) & (nodes[np.minimum(t, n - 1)] == hd)
        out_n, in_n = counts(s, sin), counts(t, din)
        out_amount, in_amount = counts(s, sin, ha), counts(t, din, ha)
        pair = np.unique(np.column_stack((hs, hd)), axis=0)
        ps = np.searchsorted(nodes, pair[:, 0])
        pt = np.searchsorted(nodes, pair[:, 1])
        pin = (ps < n) & (nodes[np.minimum(ps, n - 1)] == pair[:, 0])
        qin = (pt < n) & (nodes[np.minimum(pt, n - 1)] == pair[:, 1])
        out_u, in_u = counts(ps, pin), counts(pt, qin)
        out[:, 0], out[:, 1] = np.log1p(out_n), np.log1p(in_n)
        out[:, 2], out[:, 3] = np.log1p(out_u), np.log1p(in_u)
        out[:, 4] = np.log1p(out_amount / np.maximum(out_n, 1))
        out[:, 5] = np.log1p(in_amount / np.maximum(in_n, 1))
        for k in range(N_TYPES):
            sel = ht == k
            out[:, 6 + k] = np.log1p(counts(s, sin & sel))
            out[:, 6 + N_TYPES + k] = np.log1p(counts(t, din & sel))
        out *= LOG_SCALE
        return out


def sample_train(data, graph, ratio, seed):
    """All train positives and ratio x as many random train negatives."""
    rng = np.random.default_rng(seed)
    train = np.flatnonzero(data.split == 0)
    pos = train[data.label[train] == 1]
    neg = train[data.label[train] == 0]
    neg = rng.choice(neg, size=min(len(neg), ratio * len(pos)), replace=False)
    chosen = np.zeros(len(data), dtype=bool)
    chosen[pos] = True
    chosen[neg] = True
    return chosen


def score_rows(model, graph, data, rows_mask, chunk=4000):
    """Sigmoid scores for every row in rows_mask, ordered by row index."""
    model.eval()
    scores = np.zeros(len(data), dtype=np.float64)
    steps = np.unique(data.step[rows_mask])
    with torch.no_grad():
        for step in steps:
            rows = graph.rows_of_step(int(step))
            rows = rows[rows_mask[rows]]
            for i in range(0, len(rows), chunk):
                part = rows[i : i + chunk]
                x, edges, target, tx = graph.context(int(step), part)
                scores[part] = torch.sigmoid(model(x, edges, target, tx)).numpy()
    return scores[rows_mask]


def train(
    data, window=5, epochs=3, lr=1e-3, weight_decay=1e-4, ratio=20, seed=42, threads=4, log=print
):
    torch.manual_seed(seed)
    torch.set_num_threads(threads)
    graph = Graph(data, window)
    chosen = sample_train(data, graph, ratio, seed)
    model = TransactionGATv2()
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    loss_fn = nn.BCEWithLogitsLoss(pos_weight=torch.tensor(float(ratio)))
    val_mask = data.split == 1
    best_ap, best_state, best_epoch, history = -1.0, None, 0, []
    train_steps = np.unique(data.step[chosen])
    for epoch in range(1, epochs + 1):
        model.train()
        started, total, batches = time.time(), 0.0, 0
        for step in train_steps:
            rows = graph.rows_of_step(int(step))
            rows = rows[chosen[rows]]
            x, edges, target, tx = graph.context(int(step), rows)
            optimizer.zero_grad()
            loss = loss_fn(
                model(x, edges, target, tx), torch.from_numpy(data.label[rows].astype(np.float32))
            )
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            total, batches = total + loss.item(), batches + 1
        scores = score_rows(model, graph, data, val_mask)
        ap = float(average_precision_score(data.label[val_mask], scores))
        history.append(
            {
                "epoch": epoch,
                "train_loss": total / max(batches, 1),
                "validation_ap": ap,
                "seconds": round(time.time() - started, 1),
            }
        )
        log(f"gatv2 epoch {epoch}: {history[-1]}")
        if ap > best_ap:
            best_ap, best_epoch, best_state = ap, epoch, copy.deepcopy(model.state_dict())
    model.load_state_dict(best_state)
    return (
        model,
        graph,
        {
            "best_epoch": best_epoch,
            "history": history,
            "window_steps": window,
            "negatives_per_positive": ratio,
            "sampled_rows": int(chosen.sum()),
        },
    )
