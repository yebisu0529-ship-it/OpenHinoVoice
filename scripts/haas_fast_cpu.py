"""Fast CPU inference engine for Haas-ja models."""

from concurrent.futures import ThreadPoolExecutor
import math
from typing import Any, List, Sequence, Tuple

import torch
from torch.nn import functional as F

BLANK = 3072
DEFAULT_MAX_POS = 512

_ENCODER_LINEAR_SUFFIXES = (
    "feed_forward1.linear1.weight",
    "feed_forward1.linear2.weight",
    "self_attn.linear_q.weight",
    "self_attn.linear_k.weight",
    "self_attn.linear_v.weight",
    "self_attn.linear_out.weight",
    "conv.pointwise_conv1.weight",
    "conv.pointwise_conv2.weight",
    "feed_forward2.linear1.weight",
    "feed_forward2.linear2.weight",
)


def _positions(n: int, dtype: torch.dtype) -> torch.Tensor:
    p = torch.arange(n - 1, -n, -1, dtype=torch.float32)
    d = torch.arange(0, 1024, 2, dtype=torch.float32)
    a = p[:, None] * torch.exp(d * (-math.log(10000.0) / 1024.0))
    return torch.stack((a.sin(), a.cos()), -1).reshape(-1, 1024).to(dtype)


def _has_mkldnn() -> bool:
    return (
        torch.backends.mkldnn.is_available()
        and torch.backends.mkldnn.enabled
        and hasattr(torch.ops, "mkldnn")
        and hasattr(torch.ops.mkldnn, "_linear_pointwise")
        and hasattr(torch.ops.mkldnn, "_reorder_linear_weight")
        and hasattr(torch.ops.mkldnn, "_convolution_pointwise")
    )


def _has_int8_dynamic() -> bool:
    engines = getattr(torch.backends.quantized, "supported_engines", ())
    if "onednn" not in engines and "fbgemm" not in engines:
        return False
    return (
        hasattr(torch.ops, "quantized")
        and hasattr(torch.ops.quantized, "linear_prepack")
        and hasattr(torch.ops.quantized, "linear_dynamic")
    )


def _pack_qdyn_int8(weight: torch.Tensor) -> Any:
    scales = (weight.abs().amax(1).float().clamp_min(1e-8) / 127.0).contiguous()
    q_i8 = (
        weight.to(dtype=torch.float32, copy=True).div_(scales[:, None]).round_().clamp_(-127, 127)
    ).to(torch.int8).contiguous()
    zps = torch.zeros(weight.shape[0], dtype=torch.int64)
    qw = torch._make_per_channel_quantized_tensor(q_i8, scales, zps, 0)
    return torch.ops.quantized.linear_prepack(qw, None)


def _pack_mkldnn_bf16(weight: torch.Tensor, batch_hint: int) -> torch.Tensor:
    return torch.ops.mkldnn._reorder_linear_weight(
        weight.to(torch.bfloat16).contiguous(), batch_hint
    )


def _fold_bn_into_dw_k9(
    dw_w: torch.Tensor,
    bn_mean: torch.Tensor,
    bn_var: torch.Tensor,
    bn_w: torch.Tensor,
    bn_b: torch.Tensor,
    dtype: torch.dtype,
) -> tuple[torch.Tensor, torch.Tensor]:
    inv_std = torch.rsqrt(bn_var.float() + 1e-5)
    scale = bn_w.float() * inv_std
    # Store as (9, 1024) so depthwise conv1d runs channel-contiguous without transposes.
    new_w = (dw_w.float().squeeze(1) * scale[:, None]).t().to(dtype).contiguous()
    new_b = (bn_b.float() - bn_mean.float() * scale).to(dtype).contiguous()
    return new_w, new_b


class _ConformerBlockInt8JIT(torch.nn.Module):
    def __init__(self, block: dict[str, torch.Tensor], packed8: Sequence[Any], attn_dtype: torch.dtype) -> None:
        super().__init__()
        self.attn_is_bf16 = attn_dtype == torch.bfloat16
        self.ff1_l1 = packed8[0]
        self.ff1_l2 = packed8[1]
        self.qkv = packed8[2]
        self.ao = packed8[3]
        self.pw1 = packed8[4]
        self.pw2 = packed8[5]
        self.ff2_l1 = packed8[6]
        self.ff2_l2 = packed8[7]

        for nk in ("norm_feed_forward1", "norm_self_att", "norm_conv", "norm_feed_forward2", "norm_out"):
            self.register_buffer(nk + "_w", block[nk + ".weight"].float().contiguous())
            self.register_buffer(nk + "_b", block[nk + ".bias"].float().contiguous())
        self.register_buffer("pos_u", block["self_attn.pos_bias_u"].to(attn_dtype).unsqueeze(1).contiguous())
        self.register_buffer("pos_v", block["self_attn.pos_bias_v"].to(attn_dtype).unsqueeze(1).contiguous())
        dw_w, dw_b = _fold_bn_into_dw_k9(
            block["conv.depthwise_conv.weight"],
            block["conv.batch_norm.running_mean"],
            block["conv.batch_norm.running_var"],
            block["conv.batch_norm.weight"],
            block["conv.batch_norm.bias"],
            torch.float32,
        )
        self.register_buffer("dw_w", dw_w)
        self.register_buffer("dw_b", dw_b)

    def forward(self, x: torch.Tensor, p_t: torch.Tensor) -> torch.Tensor:
        steps = x.shape[0]

        h = F.layer_norm(x, [1024], self.norm_feed_forward1_w, self.norm_feed_forward1_b)
        h = F.silu(torch.ops.quantized.linear_dynamic(h, self.ff1_l1, reduce_range=False), inplace=True)
        x = x.add_(torch.ops.quantized.linear_dynamic(h, self.ff1_l2, reduce_range=False))

        h = F.layer_norm(x, [1024], self.norm_self_att_w, self.norm_self_att_b)
        qkv = torch.ops.quantized.linear_dynamic(h, self.qkv, reduce_range=False)
        if self.attn_is_bf16:
            qkv = qkv.to(torch.bfloat16)
        qkv4 = qkv.view(steps, 3, 8, 128).permute(1, 2, 0, 3).contiguous()
        q = qkv4[0]
        k = qkv4[1]
        v = qkv4[2]
        bd = torch.bmm(q + self.pos_v, p_t)
        st0 = bd.stride(0)
        st1 = bd.stride(1)
        st2 = bd.stride(2)
        bd_shift = bd.as_strided([8, steps, steps], [st0, st1 - st2, st2], steps - 1)
        scores = torch.bmm(q + self.pos_u, k.transpose(1, 2))
        scores.add_(bd_shift).mul_(0.08838834764831845)
        attn_out = torch.bmm(torch.softmax(scores, dim=-1), v).transpose(0, 1).reshape(steps, 1024)
        if self.attn_is_bf16:
            attn_out = attn_out.float()
        x = x.add_(torch.ops.quantized.linear_dynamic(attn_out, self.ao, reduce_range=False))

        h = F.layer_norm(x, [1024], self.norm_conv_w, self.norm_conv_b)
        h = F.glu(torch.ops.quantized.linear_dynamic(h, self.pw1, reduce_range=False), -1)
        hp = F.pad(h, [0, 0, 4, 4])
        dw = torch.addcmul(self.dw_b, hp[0:steps], self.dw_w[0])
        dw.addcmul_(hp[1 : steps + 1], self.dw_w[1])
        dw.addcmul_(hp[2 : steps + 2], self.dw_w[2])
        dw.addcmul_(hp[3 : steps + 3], self.dw_w[3])
        dw.addcmul_(hp[4 : steps + 4], self.dw_w[4])
        dw.addcmul_(hp[5 : steps + 5], self.dw_w[5])
        dw.addcmul_(hp[6 : steps + 6], self.dw_w[6])
        dw.addcmul_(hp[7 : steps + 7], self.dw_w[7])
        dw.addcmul_(hp[8 : steps + 8], self.dw_w[8])
        F.silu(dw, inplace=True)
        x = x.add_(torch.ops.quantized.linear_dynamic(dw, self.pw2, reduce_range=False))

        h = F.layer_norm(x, [1024], self.norm_feed_forward2_w, self.norm_feed_forward2_b)
        h = F.silu(torch.ops.quantized.linear_dynamic(h, self.ff2_l1, reduce_range=False), inplace=True)
        x = x.add_(torch.ops.quantized.linear_dynamic(h, self.ff2_l2, reduce_range=False))
        return F.layer_norm(x, [1024], self.norm_out_w, self.norm_out_b)


class _ConformerBlockFloatJIT(torch.nn.Module):
    def __init__(
        self,
        block: dict[str, torch.Tensor],
        packed8: Sequence[torch.Tensor],
        compute_dtype: torch.dtype,
        use_mkldnn_linear: bool,
    ) -> None:
        super().__init__()
        self.use_mkldnn_linear = use_mkldnn_linear
        self.register_buffer("ff1_l1", packed8[0])
        self.register_buffer("ff1_l2", packed8[1])
        self.register_buffer("qkv", packed8[2])
        self.register_buffer("ao", packed8[3])
        self.register_buffer("pw1", packed8[4])
        self.register_buffer("pw2", packed8[5])
        self.register_buffer("ff2_l1", packed8[6])
        self.register_buffer("ff2_l2", packed8[7])

        for nk in ("norm_feed_forward1", "norm_self_att", "norm_conv", "norm_feed_forward2", "norm_out"):
            self.register_buffer(nk + "_w", block[nk + ".weight"].to(compute_dtype).contiguous())
            self.register_buffer(nk + "_b", block[nk + ".bias"].to(compute_dtype).contiguous())
        self.register_buffer("pos_u", block["self_attn.pos_bias_u"].to(compute_dtype).unsqueeze(1).contiguous())
        self.register_buffer("pos_v", block["self_attn.pos_bias_v"].to(compute_dtype).unsqueeze(1).contiguous())
        dw_w, dw_b = _fold_bn_into_dw_k9(
            block["conv.depthwise_conv.weight"],
            block["conv.batch_norm.running_mean"],
            block["conv.batch_norm.running_var"],
            block["conv.batch_norm.weight"],
            block["conv.batch_norm.bias"],
            compute_dtype,
        )
        self.register_buffer("dw_w", dw_w)
        self.register_buffer("dw_b", dw_b)

    def forward(self, x: torch.Tensor, p_t: torch.Tensor) -> torch.Tensor:
        steps = x.shape[0]

        h = F.layer_norm(x, [1024], self.norm_feed_forward1_w, self.norm_feed_forward1_b)
        if self.use_mkldnn_linear:
            h = torch.ops.mkldnn._linear_pointwise(h, self.ff1_l1, None, "swish", [], "")
            x = x.add_(torch.ops.mkldnn._linear_pointwise(h, self.ff1_l2, None, "none", [], ""))
        else:
            h = F.silu(F.linear(h, self.ff1_l1), inplace=True)
            x = x.add_(F.linear(h, self.ff1_l2))

        h = F.layer_norm(x, [1024], self.norm_self_att_w, self.norm_self_att_b)
        if self.use_mkldnn_linear:
            qkv = torch.ops.mkldnn._linear_pointwise(h, self.qkv, None, "none", [], "")
        else:
            qkv = F.linear(h, self.qkv)
        qkv4 = qkv.view(steps, 3, 8, 128).permute(1, 2, 0, 3).contiguous()
        q = qkv4[0]
        k = qkv4[1]
        v = qkv4[2]
        bd = torch.bmm(q + self.pos_v, p_t)
        st0 = bd.stride(0)
        st1 = bd.stride(1)
        st2 = bd.stride(2)
        bd_shift = bd.as_strided([8, steps, steps], [st0, st1 - st2, st2], steps - 1)
        scores = torch.bmm(q + self.pos_u, k.transpose(1, 2))
        scores.add_(bd_shift).mul_(0.08838834764831845)
        attn_out = torch.bmm(torch.softmax(scores, dim=-1), v).transpose(0, 1).reshape(steps, 1024)
        if self.use_mkldnn_linear:
            x = x.add_(torch.ops.mkldnn._linear_pointwise(attn_out, self.ao, None, "none", [], ""))
        else:
            x = x.add_(F.linear(attn_out, self.ao))

        h = F.layer_norm(x, [1024], self.norm_conv_w, self.norm_conv_b)
        if self.use_mkldnn_linear:
            h = F.glu(torch.ops.mkldnn._linear_pointwise(h, self.pw1, None, "none", [], ""), -1)
        else:
            h = F.glu(F.linear(h, self.pw1), -1)
        hp = F.pad(h, [0, 0, 4, 4])
        dw = torch.addcmul(self.dw_b, hp[0:steps], self.dw_w[0])
        dw.addcmul_(hp[1 : steps + 1], self.dw_w[1])
        dw.addcmul_(hp[2 : steps + 2], self.dw_w[2])
        dw.addcmul_(hp[3 : steps + 3], self.dw_w[3])
        dw.addcmul_(hp[4 : steps + 4], self.dw_w[4])
        dw.addcmul_(hp[5 : steps + 5], self.dw_w[5])
        dw.addcmul_(hp[6 : steps + 6], self.dw_w[6])
        dw.addcmul_(hp[7 : steps + 7], self.dw_w[7])
        dw.addcmul_(hp[8 : steps + 8], self.dw_w[8])
        F.silu(dw, inplace=True)
        if self.use_mkldnn_linear:
            x = x.add_(torch.ops.mkldnn._linear_pointwise(dw, self.pw2, None, "none", [], ""))
        else:
            x = x.add_(F.linear(dw, self.pw2))

        h = F.layer_norm(x, [1024], self.norm_feed_forward2_w, self.norm_feed_forward2_b)
        if self.use_mkldnn_linear:
            h = torch.ops.mkldnn._linear_pointwise(h, self.ff2_l1, None, "swish", [], "")
            x = x.add_(torch.ops.mkldnn._linear_pointwise(h, self.ff2_l2, None, "none", [], ""))
        else:
            h = F.silu(F.linear(h, self.ff2_l1), inplace=True)
            x = x.add_(F.linear(h, self.ff2_l2))
        return F.layer_norm(x, [1024], self.norm_out_w, self.norm_out_b)


class _EncoderJIT(torch.nn.Module):
    def __init__(self, blocks: torch.nn.ModuleList, joint_enc_w: torch.Tensor, joint_enc_b: torch.Tensor) -> None:
        super().__init__()
        self.blocks = blocks
        self.register_buffer("joint_enc_w", joint_enc_w.float().contiguous())
        self.register_buffer("joint_enc_b", joint_enc_b.float().contiguous())

    def forward(self, x: torch.Tensor, pos_cache: List[torch.Tensor], p_start: int, p_end: int) -> torch.Tensor:
        for i, blk in enumerate(self.blocks):
            x = blk(x, pos_cache[i][:, :, p_start:p_end])
        if x.dtype != torch.float32:
            x = x.float()
        return F.linear(x, self.joint_enc_w, self.joint_enc_b)


class _FastDecoderB1JIT(torch.nn.Module):
    def __init__(self, model: Any, use_mkldnn_bf16: bool) -> None:
        super().__init__()
        self.use_bf16 = use_mkldnn_bf16
        self.register_buffer("embed_w", model.w["decoder.prediction.embed.weight"].float().contiguous())
        self.register_buffer("final_nw", model.pred["final_norm.weight"].float().contiguous())
        self.register_buffer("final_nb", model.pred["final_norm.bias"].float().contiguous())

        jpred_w = model.w["joint.pred.weight"].float().contiguous()
        jpred_b = model.w["joint.pred.bias"].float().contiguous()
        wj = model.w["joint.joint_net.2.weight"].float().contiguous()
        bj = model.w["joint.joint_net.2.bias"].float().contiguous()

        self.register_buffer("jpred_w", _pack_mkldnn_bf16(jpred_w, 1) if use_mkldnn_bf16 else jpred_w)
        self.register_buffer("jpred_b", jpred_b.to(torch.bfloat16).contiguous() if use_mkldnn_bf16 else jpred_b)
        self.register_buffer("wj", _pack_mkldnn_bf16(wj, 1) if use_mkldnn_bf16 else wj)
        self.register_buffer("bj", bj.to(torch.bfloat16).contiguous() if use_mkldnn_bf16 else bj)

        for i, kw in enumerate(model.kda):
            fused_in = torch.cat(
                [kw["qkv"], kw["f_proj.0.weight"], kw["g_proj.0.weight"], kw["b_proj.weight"]],
                dim=0,
            ).float().contiguous()
            cw = kw["conv"].float().contiguous()
            o_proj = kw["o_proj.weight"].float().contiguous()
            self.register_buffer(f"l{i}_nw", model.pred[f"norms.{i}.weight"].float().contiguous())
            self.register_buffer(f"l{i}_nb", model.pred[f"norms.{i}.bias"].float().contiguous())
            self.register_buffer(f"l{i}_fused_in", _pack_mkldnn_bf16(fused_in, 1) if use_mkldnn_bf16 else fused_in)
            self.register_buffer(f"l{i}_f1", kw["f_proj.1.weight"].float().contiguous())
            self.register_buffer(f"l{i}_dt_bias", kw["dt_bias"].float().contiguous())
            self.register_buffer(f"l{i}_neg_exp_A", (-kw["A_log"].float().exp()).unsqueeze(1).contiguous())
            self.register_buffer(f"l{i}_cw0", cw[:, 0].contiguous())
            self.register_buffer(f"l{i}_cw1", cw[:, 1].contiguous())
            self.register_buffer(f"l{i}_cw2", cw[:, 2].contiguous())
            self.register_buffer(f"l{i}_cw3", cw[:, 3].contiguous())
            self.register_buffer(f"l{i}_o_norm_w", kw["o_norm.weight"].float().contiguous())
            self.register_buffer(f"l{i}_g1_w", kw["g_proj.1.weight"].float().contiguous())
            self.register_buffer(f"l{i}_g1_b", kw["g_proj.1.bias"].float().contiguous())
            self.register_buffer(f"l{i}_o_proj", _pack_mkldnn_bf16(o_proj, 1) if use_mkldnn_bf16 else o_proj)

        # Precompute the audio-independent initial KDA state after emitting BLANK.
        with torch.inference_mode():
            z = torch.zeros(960, dtype=torch.float32)
            m0 = torch.zeros(5, 64, 64, dtype=torch.float32)
            m1 = torch.zeros(5, 64, 64, dtype=torch.float32)
            pred, h0_0, h0_1, h0_2, h1_0, h1_1, h1_2 = self.predict_one(BLANK, z, z, z, m0, z, z, z, m1)
            self.register_buffer("b_pred", pred)
            self.register_buffer("b_h0_0", h0_0)
            self.register_buffer("b_h0_1", h0_1)
            self.register_buffer("b_h0_2", h0_2)
            self.register_buffer("b_m0", m0)
            self.register_buffer("b_h1_0", h1_0)
            self.register_buffer("b_h1_1", h1_1)
            self.register_buffer("b_h1_2", h1_2)
            self.register_buffer("b_m1", m1)

    def step_layer(
        self,
        x: torch.Tensor,
        h0: torch.Tensor,
        h1: torch.Tensor,
        h2: torch.Tensor,
        mem: torch.Tensor,
        nw: torch.Tensor,
        nb: torch.Tensor,
        fused_in: torch.Tensor,
        f1: torch.Tensor,
        dt_bias: torch.Tensor,
        neg_exp_A: torch.Tensor,
        cw0: torch.Tensor,
        cw1: torch.Tensor,
        cw2: torch.Tensor,
        cw3: torch.Tensor,
        o_norm_w: torch.Tensor,
        g1_w: torch.Tensor,
        g1_b: torch.Tensor,
        o_proj: torch.Tensor,
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        h = F.layer_norm(x, [640], nw, nb)
        if self.use_bf16:
            proj = torch.ops.mkldnn._linear_pointwise(
                h.unsqueeze(0).to(torch.bfloat16), fused_in, None, "none", [], ""
            ).squeeze(0).float()
        else:
            proj = torch.mv(fused_in, h)
        qkv_in = proj[:960]
        f0 = proj[960:1024]
        g0 = proj[1024:1088]
        beta = torch.sigmoid(proj[1088:1093])

        conv_out = torch.mul(h0, cw0)
        conv_out.addcmul_(h1, cw1)
        conv_out.addcmul_(h2, cw2)
        conv_out.addcmul_(qkv_in, cw3)

        qkv_act = F.silu(conv_out, inplace=True).view(3, 5, 64)
        qk = qkv_act[:2]
        qk = qk * torch.rsqrt((qk * qk).sum(-1, keepdim=True).add_(1e-6))
        q = qk[0]
        k = qk[1]
        v = qkv_act[2]

        f = torch.mv(f1, f0).add_(dt_bias)
        decay = (neg_exp_A * F.softplus(f).view(5, 64)).exp_()
        mem.mul_(decay.unsqueeze(2))
        err = v - torch.bmm(k.unsqueeze(1), mem).squeeze(1)
        bk = beta.unsqueeze(1) * k
        mem.baddbmm_(bk.unsqueeze(2), err.unsqueeze(1))
        y = torch.bmm((q * 0.125).unsqueeze(1), mem).squeeze(1)
        y = y * torch.rsqrt((y * y).mean(-1, keepdim=True).add_(1e-5)) * o_norm_w
        gate = torch.addmv(g1_b, g1_w, g0).sigmoid_()
        yg = y.reshape(320) * gate
        if self.use_bf16:
            out = x + torch.ops.mkldnn._linear_pointwise(
                yg.unsqueeze(0).to(torch.bfloat16), o_proj, None, "none", [], ""
            ).squeeze(0).float()
        else:
            out = x + torch.mv(o_proj, yg)
        return out, h1, h2, qkv_in

    def predict_one(
        self,
        label_id: int,
        h0_0: torch.Tensor,
        h0_1: torch.Tensor,
        h0_2: torch.Tensor,
        m0: torch.Tensor,
        h1_0: torch.Tensor,
        h1_1: torch.Tensor,
        h1_2: torch.Tensor,
        m1: torch.Tensor,
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        x = self.embed_w[label_id]
        x, h0_0, h0_1, h0_2 = self.step_layer(
            x, h0_0, h0_1, h0_2, m0, self.l0_nw, self.l0_nb, self.l0_fused_in,
            self.l0_f1, self.l0_dt_bias, self.l0_neg_exp_A,
            self.l0_cw0, self.l0_cw1, self.l0_cw2, self.l0_cw3,
            self.l0_o_norm_w, self.l0_g1_w, self.l0_g1_b, self.l0_o_proj,
        )
        x, h1_0, h1_1, h1_2 = self.step_layer(
            x, h1_0, h1_1, h1_2, m1, self.l1_nw, self.l1_nb, self.l1_fused_in,
            self.l1_f1, self.l1_dt_bias, self.l1_neg_exp_A,
            self.l1_cw0, self.l1_cw1, self.l1_cw2, self.l1_cw3,
            self.l1_o_norm_w, self.l1_g1_w, self.l1_g1_b, self.l1_o_proj,
        )
        x = F.layer_norm(x, [640], self.final_nw, self.final_nb)
        if self.use_bf16:
            pred = torch.ops.mkldnn._linear_pointwise(
                x.unsqueeze(0).to(torch.bfloat16), self.jpred_w, self.jpred_b, "none", [], ""
            ).squeeze(0).float()
        else:
            pred = torch.addmv(self.jpred_b, self.jpred_w, x)
        return pred, h0_0, h0_1, h0_2, h1_0, h1_1, h1_2

    def forward(self, enc_2d: torch.Tensor, length: int) -> List[int]:
        h0_0 = self.b_h0_0
        h0_1 = self.b_h0_1
        h0_2 = self.b_h0_2
        m0 = self.b_m0.clone()
        h1_0 = self.b_h1_0
        h1_1 = self.b_h1_1
        h1_2 = self.b_h1_2
        m1 = self.b_m1.clone()
        pred = self.b_pred
        t: int = 0
        count: int = 0
        tokens: List[int] = []
        while t < length:
            inp = F.relu(enc_2d[t] + pred)
            if self.use_bf16:
                scores = torch.ops.mkldnn._linear_pointwise(
                    inp.unsqueeze(0).to(torch.bfloat16), self.wj, self.bj, "none", [], ""
                ).squeeze(0)
            else:
                scores = torch.addmv(self.bj, self.wj, inp)
            idx = int(torch.argmax(scores[:3073]).item())
            dt = int(torch.argmax(scores[3073:]).item())
            if idx != 3072:
                tokens.append(idx)
                count += 1
                if count >= 10 and dt < 1:
                    dt = 1
                if dt > 0:
                    count = 0
                t += dt
                if t >= length:
                    break
                pred, h0_0, h0_1, h0_2, h1_0, h1_1, h1_2 = self.predict_one(
                    idx, h0_0, h0_1, h0_2, m0, h1_0, h1_1, h1_2, m1
                )
            else:
                if dt < 1:
                    dt = 1
                count = 0
                t += dt
        return tokens


class FastHaasCPU:
    """CPU-optimized execution wrapper around a loaded Haas model."""

    def __init__(self, model: Any, *, mode: str = "auto", max_pos: int = DEFAULT_MAX_POS) -> None:
        if model.device.type != "cpu":
            raise ValueError(f"optimize_cpu requires a CPU model, got device={model.device}")

        self.device = model.device
        self.dtype = model.dtype
        self.vocab = model.vocab
        self.tokenizer = model.tokenizer
        self.w = model.w

        mkldnn_ok = _has_mkldnn()
        int8_ok = _has_int8_dynamic()
        if mode == "auto":
            if int8_ok:
                backend = "int8"
            elif self.dtype == torch.bfloat16 and mkldnn_ok:
                backend = "bf16"
            else:
                backend = "fp32"
        elif mode in ("int8", "bf16", "fp32"):
            if mode == "int8" and not int8_ok:
                raise RuntimeError("INT8 dynamic linear backend is not available in this PyTorch build")
            if mode == "bf16" and not (self.dtype == torch.bfloat16 and mkldnn_ok):
                raise RuntimeError("BF16 MKLDNN backend requires bfloat16 model weights and enabled MKLDNN")
            backend = mode
        else:
            raise ValueError(f"Unsupported mode: {mode!r}")

        self.backend = backend
        self._use_mkldnn_conv = mkldnn_ok
        self._use_bf16_ops = self.dtype == torch.bfloat16 and mkldnn_ok
        self._attn_dtype = torch.bfloat16 if self.dtype == torch.bfloat16 else torch.float32
        self._enc_in_dtype = torch.float32 if backend == "int8" else self._attn_dtype

        # Frontend weights (NHWC channels_last + folded *32 on pre_encode.out).
        self._window = model.w["preprocessor.featurizer.window"].float().contiguous()
        self._fb = model.w["preprocessor.featurizer.fb"].squeeze(0).float().contiguous()
        self._pre_convs: list[tuple[torch.Tensor, torch.Tensor, list[int], list[int], int, str]] = []
        for j in (0, 2, 3, 5, 6):
            p = f"encoder.pre_encode.conv.{j}"
            down = j in (0, 2, 5)
            cw = model.w[p + ".weight"].to(self.dtype, memory_format=torch.channels_last)
            cb = model.w[p + ".bias"].to(self.dtype).contiguous()
            self._pre_convs.append(
                (
                    cw,
                    cb,
                    [1, 1] if down else [0, 0],
                    [2, 2] if down else [1, 1],
                    256 if j in (2, 5) else 1,
                    "relu" if j in (0, 3, 6) else "none",
                )
            )
        out_w = (model.w["encoder.pre_encode.out.weight"].float() * 32.0).to(self.dtype).contiguous()
        out_b = (model.w["encoder.pre_encode.out.bias"].float() * 32.0).to(self.dtype).contiguous()
        self._pre_out_w = _pack_mkldnn_bf16(out_w, 128) if self._use_bf16_ops else out_w
        self._pre_out_b = out_b

        # Pack one Conformer block at a time (8 matrices in parallel) and immediately drop
        # the source block's unpacked linear weights to keep peak RSS low.
        self._pos_weights = [
            b["self_attn.linear_pos.weight"].flatten(1).to(self._attn_dtype).contiguous()
            for b in model.blocks
        ]

        if backend == "int8":
            pack_fn = _pack_qdyn_int8
        elif backend == "bf16":
            pack_fn = lambda w: _pack_mkldnn_bf16(w, 128)
        else:
            pack_fn = lambda w: w.float().contiguous()

        workers = min(8, max(1, torch.get_num_threads()))
        jit_block_list: list[torch.nn.Module] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for i, b in enumerate(model.blocks):
                block_mats = (
                    b["feed_forward1.linear1.weight"].flatten(1),
                    b["feed_forward1.linear2.weight"].flatten(1).float() * 0.5,
                    torch.cat(
                        [
                            b["self_attn.linear_q.weight"].flatten(1),
                            b["self_attn.linear_k.weight"].flatten(1),
                            b["self_attn.linear_v.weight"].flatten(1),
                        ],
                        dim=0,
                    ).contiguous(),
                    b["self_attn.linear_out.weight"].flatten(1),
                    b["conv.pointwise_conv1.weight"].flatten(1),
                    b["conv.pointwise_conv2.weight"].flatten(1),
                    b["feed_forward2.linear1.weight"].flatten(1),
                    b["feed_forward2.linear2.weight"].flatten(1).float() * 0.5,
                )
                packed8 = list(pool.map(pack_fn, block_mats))
                if backend == "int8":
                    jit_block_list.append(_ConformerBlockInt8JIT(b, packed8, self._attn_dtype))
                else:
                    jit_block_list.append(
                        _ConformerBlockFloatJIT(
                            b,
                            packed8,
                            self._attn_dtype,
                            use_mkldnn_linear=(backend == "bf16"),
                        )
                    )
                for suffix in _ENCODER_LINEAR_SUFFIXES:
                    b.pop(suffix, None)
                    model.w.pop(f"encoder.layers.{i}.{suffix}", None)
                del block_mats

        jit_blocks = torch.nn.ModuleList(jit_block_list)
        encoder_mod = _EncoderJIT(jit_blocks, model.w["joint.enc.weight"], model.w["joint.enc.bias"]).eval()
        self._encoder_jit = torch.jit.script(encoder_mod)

        decoder_mod = _FastDecoderB1JIT(model, use_mkldnn_bf16=self._use_bf16_ops).eval()
        self._decoder_jit = torch.jit.freeze(torch.jit.script(decoder_mod))

        self._max_pos = 0
        self._pos_proj_cache: list[torch.Tensor] = []
        self._ensure_pos_cache(max_pos)

        # Prime TorchScript's profiling executor once with tiny synthetic shapes so user calls avoid compile spikes.
        with torch.inference_mode():
            dummy_x = torch.zeros(4, 1024, dtype=self._enc_in_dtype)
            p_start = self._max_pos - 4
            p_end = self._max_pos + 3
            for _ in range(2):
                dummy_enc = self._encoder_jit(dummy_x, self._pos_proj_cache, p_start, p_end)
                _ = self._decoder_jit(dummy_enc, 1)

    def _ensure_pos_cache(self, steps: int) -> None:
        if steps <= self._max_pos:
            return
        new_max = max(steps, self._max_pos * 2 if self._max_pos else steps)
        with torch.inference_mode():
            pos_full = _positions(new_max, self._attn_dtype)
            self._pos_proj_cache = [
                F.linear(pos_full, wp)
                .view(2 * new_max - 1, 8, 128)
                .permute(1, 2, 0)
                .contiguous()
                for wp in self._pos_weights
            ]
            self._max_pos = new_max

    def _frontend_one(self, wave: torch.Tensor) -> tuple[torch.Tensor, int]:
        if wave.device.type != "cpu" or wave.dtype != torch.float32:
            wave = wave.to(device="cpu", dtype=torch.float32)
        if wave.ndim != 1:
            wave = wave.reshape(-1)
        if not wave.is_contiguous():
            wave = wave.contiguous()

        orig_len = wave.shape[0]
        length_samples = max(orig_len, 480)
        wv = F.pad(wave, (0, 480 - orig_len)) if orig_len < 480 else wave

        pe = torch.empty_like(wv)
        pe[0] = wv[0]
        pe[1:] = wv[1:] - 0.97 * wv[:-1]

        spec = torch.stft(pe, 512, 160, 400, self._window, pad_mode="constant", return_complex=True)
        mel = (self._fb @ (spec.real.square() + spec.imag.square()) + 2**-24).log()
        mel_len = length_samples // 160
        mel_valid = mel[:, :mel_len]
        avg = mel_valid.mean(-1, keepdim=True)
        diff = mel_valid - avg
        std = (diff.square().sum(-1, keepdim=True) / (mel_len - 1)).sqrt()
        normed = diff / (std + 1e-5)

        t_mel = mel.shape[1]
        pad_total = t_mel - mel_len + (-t_mel % 16)
        x = (
            F.pad(normed.transpose(0, 1), (0, 0, 0, pad_total))
            .unsqueeze(0)
            .unsqueeze(0)
            .to(self.dtype, memory_format=torch.channels_last)
        )

        if self._use_mkldnn_conv:
            mk_conv = torch.ops.mkldnn._convolution_pointwise
            for cw, cb, pad, stride, groups, attr in self._pre_convs:
                x = mk_conv(x, cw, cb, pad, stride, [1, 1], groups, attr, [], "")
        else:
            for cw, cb, pad, stride, groups, attr in self._pre_convs:
                x = F.conv2d(x, cw, cb, stride=stride[0], padding=pad[0], groups=groups)
                if attr == "relu":
                    x = F.relu(x, inplace=True)

        valid_steps = (mel_len + 7) // 8
        # Truncating trailing pad frames here is exact: self-attention masks keys >= valid_steps
        # and the conv module zeroes frames >= valid_steps before zero-padded depthwise conv1d.
        x = x.squeeze(0).transpose(0, 1)[:valid_steps].reshape(valid_steps, 4096)
        if self._use_bf16_ops:
            x = torch.ops.mkldnn._linear_pointwise(x, self._pre_out_w, self._pre_out_b, "none", [], "")
        else:
            x = F.linear(x, self._pre_out_w, self._pre_out_b)
        if x.dtype != self._enc_in_dtype:
            x = x.to(self._enc_in_dtype)
        return x, valid_steps

    def _transcribe_one(self, wave: torch.Tensor) -> str:
        x, valid_steps = self._frontend_one(wave)
        self._ensure_pos_cache(valid_steps)
        enc = self._encoder_jit(
            x,
            self._pos_proj_cache,
            self._max_pos - valid_steps,
            self._max_pos + valid_steps - 1,
        )
        tokens = self._decoder_jit(enc, valid_steps)
        return self.tokenizer.decode(tokens)

    @torch.inference_mode()
    def transcribe(self, waves: Sequence[torch.Tensor]) -> list[str]:
        if not waves:
            return []
        return [self._transcribe_one(w) for w in waves]


def optimize_cpu(model: Any, *, mode: str = "auto", max_pos: int = DEFAULT_MAX_POS) -> FastHaasCPU:
    """Optimize a CPU-loaded Haas instance for fast offline transcription."""
    return FastHaasCPU(model, mode=mode, max_pos=max_pos)
