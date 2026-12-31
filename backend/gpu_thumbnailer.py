"""Headless Vulkan/D3D12 PBR GPU 3D Thumbnail Renderer powered by wgpu.

Renders smooth-creased Cook-Torrance GGX PBR thumbnails with 4x MSAA, 3-point
studio lighting, procedural IBL reflection, height-based contact AO, and ACES
Filmic tone mapping directly on the user's discrete/integrated GPU (Intel Arc,
AMD Radeon, NVIDIA RTX) with automatic transparent fallback to CPU.
"""

from __future__ import annotations

import math
import struct
import threading
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from backend.gpu_runtime import DEFAULT_GPU_CONFIG, get_preferred_wgpu_adapter, load_gpu_config

_LOCK = threading.RLock()
_STATE: dict[str, Any] = {
    "device": None,
    "pipeline": None,
    "bind_group_layout": None,
    "adapter_info": None,
    "config_sig": None,
    "failed": False,
}

_WGSL_PBR_SHADER = """
struct Uniforms {
    rot: mat4x4<f32>,
    proj: vec4<f32>,      // x: scaleX, y: scaleY, z: yOffset, w: zScale
    material: vec4<f32>,  // x: roughness, y: metalness, z: aoStrength, w: exposure
};

@group(0) @binding(0)
var<uniform> u: Uniforms;

struct VertexIn {
    @location(0) pos: vec3<f32>,
    @location(1) normal: vec3<f32>,
    @location(2) color: vec3<f32>,
};

struct VertexOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) normal_v: vec3<f32>,
    @location(1) color: vec3<f32>,
    @location(2) local_z: f32,
};

@vertex
fn vs_main(in: VertexIn) -> VertexOut {
    var out: VertexOut;
    let pv = (u.rot * vec4<f32>(in.pos, 1.0)).xyz;
    let nv = (u.rot * vec4<f32>(in.normal, 0.0)).xyz;
    out.clip_pos = vec4<f32>(
        pv.x * u.proj.x,
        pv.y * u.proj.y + u.proj.z,
        clamp(0.5 - pv.z * u.proj.w, 0.02, 0.98),
        1.0
    );
    out.normal_v = nv;
    out.color = in.color;
    out.local_z = in.pos.z;
    return out;
}

fn distribution_ggx(ndoth: f32, roughness: f32) -> f32 {
    let a = roughness * roughness;
    let a2 = a * a;
    let denom = ndoth * ndoth * (a2 - 1.0) + 1.0;
    return a2 / max(3.14159265 * denom * denom, 0.0001);
}

fn geometry_schlick_ggx(ndotv: f32, roughness: f32) -> f32 {
    let r = roughness + 1.0;
    let k = (r * r) / 8.0;
    return ndotv / max(ndotv * (1.0 - k) + k, 0.0001);
}

fn fresnel_schlick(cos_theta: f32, f0: vec3<f32>) -> vec3<f32> {
    return f0 + (vec3<f32>(1.0) - f0) * pow(clamp(1.0 - cos_theta, 0.0, 1.0), 5.0);
}

fn eval_pbr_light(
    n: vec3<f32>,
    v: vec3<f32>,
    l: vec3<f32>,
    radiance: vec3<f32>,
    albedo: vec3<f32>,
    roughness: f32,
    metalness: f32,
    f0: vec3<f32>
) -> vec3<f32> {
    let ndotl = max(dot(n, l), 0.0);
    if (ndotl <= 0.0001) {
        return vec3<f32>(0.0);
    }
    let h = normalize(v + l);
    let ndotv = max(dot(n, v), 0.001);
    let ndoth = max(dot(n, h), 0.0);
    let hdotv = max(dot(h, v), 0.0);

    let d = distribution_ggx(ndoth, roughness);
    let g = geometry_schlick_ggx(ndotv, roughness) * geometry_schlick_ggx(ndotl, roughness);
    let f = fresnel_schlick(hdotv, f0);

    let spec = (d * g * f) / max(4.0 * ndotv * ndotl, 0.001);
    let kd = (vec3<f32>(1.0) - f) * (1.0 - metalness);
    let diff = kd * albedo / 3.14159265;
    return (diff + spec) * radiance * ndotl;
}

fn aces_filmic(x: vec3<f32>) -> vec3<f32> {
    let a = 2.51;
    let b = 0.03;
    let c = 2.43;
    let d = 0.59;
    let e = 0.14;
    return clamp((x * (a * x + b)) / (x * (c * x + d) + e), vec3<f32>(0.0), vec3<f32>(1.0));
}

@fragment
fn fs_main(in: VertexOut) -> @location(0) vec4<f32> {
    let v = vec3<f32>(0.0, 0.0, 1.0);
    let n_raw = normalize(in.normal_v);
    let n = select(-n_raw, n_raw, dot(n_raw, v) >= 0.0);

    let albedo = pow(clamp(in.color, vec3<f32>(0.0), vec3<f32>(1.0)), vec3<f32>(2.2));
    let roughness = clamp(u.material.x, 0.08, 0.95);
    let metalness = clamp(u.material.y, 0.0, 0.95);
    let f0 = mix(vec3<f32>(0.04), albedo, metalness);

    // 3-point studio lighting rig
    let l_key = normalize(vec3<f32>(0.54, 0.72, 0.68));
    let l_fill = normalize(vec3<f32>(-0.76, 0.28, 0.52));
    let l_rim = normalize(vec3<f32>(-0.18, 0.78, -0.56));

    var color = vec3<f32>(0.0);
    color += eval_pbr_light(n, v, l_key, vec3<f32>(1.00, 0.97, 0.92) * 2.35, albedo, roughness, metalness, f0);
    color += eval_pbr_light(n, v, l_fill, vec3<f32>(0.66, 0.84, 1.00) * 0.95, albedo, roughness, metalness, f0);
    color += eval_pbr_light(n, v, l_rim, vec3<f32>(0.85, 0.91, 1.00) * 1.10, albedo, roughness, metalness, f0);

    // Procedural studio hemisphere IBL + reflection
    let up_mix = clamp(n.y * 0.5 + 0.5, 0.0, 1.0);
    let hemi = mix(vec3<f32>(0.10, 0.13, 0.19), vec3<f32>(0.36, 0.42, 0.52), up_mix);
    let r_vec = reflect(-v, n);
    let env_band = smoothstep(-0.15, 0.65, r_vec.y);
    let env_col = mix(vec3<f32>(0.08, 0.11, 0.16), vec3<f32>(0.62, 0.72, 0.86), env_band);
    let fres = fresnel_schlick(max(dot(n, v), 0.0), f0);
    let spec_ibl = env_col * fres * (1.0 - roughness * 0.65) * 0.52;

    // Subtle height-based ground contact ambient occlusion + silhouette rim pop
    let height_ao = mix(1.0 - u.material.z * 0.28, 1.0, smoothstep(-0.95, -0.20, in.local_z));
    let rim_glow = pow(1.0 - max(dot(n, v), 0.0), 3.2) * 0.14 * vec3<f32>(0.78, 0.88, 1.00);

    color += (hemi * albedo * (1.0 - metalness * 0.6) + spec_ibl) * height_ao + rim_glow;
    color = aces_filmic(color * u.material.w);
    let srgb = pow(color, vec3<f32>(1.0 / 2.2));
    return vec4<f32>(srgb, 1.0);
}
"""


def reset_wgpu_thumbnailer() -> None:
    """Release cached wgpu pipeline/device so new GPU preferences take effect immediately."""
    with _LOCK:
        _STATE["device"] = None
        _STATE["pipeline"] = None
        _STATE["bind_group_layout"] = None
        _STATE["adapter_info"] = None
        _STATE["config_sig"] = None
        _STATE["failed"] = False


def _ensure_wgpu_pipeline(config: dict[str, Any] | None = None) -> tuple[Any, Any, Any, dict[str, Any]] | None:
    cfg = config or DEFAULT_GPU_CONFIG
    if cfg.get("renderer_backend") == "cpu":
        return None
    sig = (cfg.get("renderer_backend"), cfg.get("preferred_adapter"))

    with _LOCK:
        if _STATE["config_sig"] == sig:
            if _STATE["pipeline"] is not None:
                return _STATE["device"], _STATE["pipeline"], _STATE["bind_group_layout"], _STATE["adapter_info"]
            if _STATE["failed"]:
                return None

        try:
            import wgpu  # type: ignore[import-not-found]

            adapter, ad_info = get_preferred_wgpu_adapter(cfg)
            if adapter is None or ad_info is None:
                _STATE["config_sig"] = sig
                _STATE["failed"] = True
                return None
            if ad_info.get("adapter_type") == "cpu":
                _STATE["config_sig"] = sig
                _STATE["failed"] = True
                return None

            device = adapter.request_device_sync()
            shader = device.create_shader_module(code=_WGSL_PBR_SHADER)
            bgl = device.create_bind_group_layout(
                entries=[
                    {
                        "binding": 0,
                        "visibility": wgpu.ShaderStage.VERTEX | wgpu.ShaderStage.FRAGMENT,
                        "buffer": {"type": wgpu.BufferBindingType.uniform},
                    }
                ]
            )
            pl = device.create_pipeline_layout(bind_group_layouts=[bgl])
            pipeline = device.create_render_pipeline(
                layout=pl,
                vertex={
                    "module": shader,
                    "entry_point": "vs_main",
                    "buffers": [
                        {
                            "array_stride": 36,
                            "step_mode": wgpu.VertexStepMode.vertex,
                            "attributes": [
                                {"format": wgpu.VertexFormat.float32x3, "offset": 0, "shader_location": 0},
                                {"format": wgpu.VertexFormat.float32x3, "offset": 12, "shader_location": 1},
                                {"format": wgpu.VertexFormat.float32x3, "offset": 24, "shader_location": 2},
                            ],
                        }
                    ],
                },
                primitive={
                    "topology": wgpu.PrimitiveTopology.triangle_list,
                    "front_face": wgpu.FrontFace.ccw,
                    "cull_mode": wgpu.CullMode.none,
                },
                depth_stencil={
                    "format": wgpu.TextureFormat.depth24plus,
                    "depth_write_enabled": True,
                    "depth_compare": wgpu.CompareFunction.less,
                },
                multisample={
                    "count": 4,
                    "mask": 0xFFFFFFFF,
                    "alpha_to_coverage_enabled": False,
                },
                fragment={
                    "module": shader,
                    "entry_point": "fs_main",
                    "targets": [{"format": wgpu.TextureFormat.rgba8unorm}],
                },
            )
            _STATE["device"] = device
            _STATE["pipeline"] = pipeline
            _STATE["bind_group_layout"] = bgl
            _STATE["adapter_info"] = ad_info
            _STATE["config_sig"] = sig
            _STATE["failed"] = False
            return device, pipeline, bgl, ad_info
        except Exception:
            _STATE["config_sig"] = sig
            _STATE["failed"] = True
            return None


def _compute_smooth_crease_normals(
    verts: np.ndarray,
    faces: np.ndarray,
    crease_deg: float = 42.0,
) -> np.ndarray:
    """Compute per-corner normals: smooth across curved surfaces, crisp on sharp CAD edges."""
    tri_pts = verts[faces]  # (F, 3, 3)
    e1 = tri_pts[:, 1, :] - tri_pts[:, 0, :]
    e2 = tri_pts[:, 2, :] - tri_pts[:, 0, :]
    fn_raw = np.cross(e1, e2)
    fn_len = np.linalg.norm(fn_raw, axis=1, keepdims=True)
    fn = fn_raw / np.maximum(fn_len, 1e-8)

    # Check if vertices are actually shared (soup meshes have len(verts) == 3 * len(faces))
    n_verts = len(verts)
    n_faces = len(faces)
    if n_verts >= n_faces * 3:
        return np.repeat(fn[:, None, :], 3, axis=1).astype(np.float32)

    # Accumulate area-weighted face normals at each vertex
    v_acc = np.zeros((n_verts, 3), dtype=np.float32)
    np.add.at(v_acc, faces[:, 0], fn_raw)
    np.add.at(v_acc, faces[:, 1], fn_raw)
    np.add.at(v_acc, faces[:, 2], fn_raw)
    v_len = np.linalg.norm(v_acc, axis=1, keepdims=True)
    v_norm = v_acc / np.maximum(v_len, 1e-8)

    corner_smooth = v_norm[faces]  # (F, 3, 3)
    fn_exp = fn[:, None, :]  # (F, 1, 3)
    cos_thresh = math.cos(math.radians(crease_deg))
    dots = np.sum(corner_smooth * fn_exp, axis=2, keepdims=True)
    use_smooth = dots >= cos_thresh
    out = np.where(use_smooth, corner_smooth, np.broadcast_to(fn_exp, corner_smooth.shape))
    return out.astype(np.float32, copy=False)


def _build_rotation_mat4(yaw_deg: float, pitch_deg: float) -> np.ndarray:
    """Build column-major 4x4 rotation matrix matching `_project_iso` (Z-up -> view Y-up)."""
    yaw = math.radians(yaw_deg)
    pitch = math.radians(pitch_deg)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)

    # x_v =  cy * x - sy * y
    # y_v = -sp*sy * x - sp*cy * y + cp * z
    # z_v =  cp*sy * x + cp*cy * y + sp * z
    m = np.array(
        [
            [cy, -sy, 0.0, 0.0],
            [-sp * sy, -sp * cy, cp, 0.0],
            [cp * sy, cp * cy, sp, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float32,
    )
    # WGSL mat4x4<f32> expects column-major order -> transpose row-major numpy matrix
    return np.ascontiguousarray(m.T, dtype=np.float32)


def render_triangles_wgpu(
    verts: np.ndarray,
    faces: np.ndarray,
    fcols: np.ndarray,
    size: int,
    yaw_deg: float = 38.0,
    pitch_deg: float = 26.0,
    *,
    config: dict[str, Any] | None = None,
    config_path: Path | None = None,
    roughness: float = 0.36,
    metalness: float = 0.14,
) -> Image.Image | None:
    """Render mesh triangles onto a transparent RGBA Image using wgpu 4x MSAA PBR.

    Returns `None` if GPU rendering is disabled or unavailable (caller falls back to CPU).
    """
    if len(faces) == 0 or size < 8:
        return None

    cfg = config if config is not None else load_gpu_config(config_path)
    ctx = _ensure_wgpu_pipeline(cfg)
    if ctx is None:
        return None
    device, pipeline, bgl, _ = ctx

    import wgpu  # type: ignore[import-not-found]

    v = np.asarray(verts, dtype=np.float32)
    f = np.asarray(faces, dtype=np.int64)
    c = np.asarray(fcols, dtype=np.float32)
    if c.max(initial=0.0) > 1.0:
        c = np.clip(c / 255.0, 0.0, 1.0)

    vmin = v.min(axis=0)
    vmax = v.max(axis=0)
    center = (vmin + vmax) * 0.5
    ext = vmax - vmin
    scale = float(np.linalg.norm(ext))
    if not math.isfinite(scale) or scale < 1e-6:
        scale = 1.0
    v_norm = (v - center) / (scale * 0.5)

    normals = _compute_smooth_crease_normals(v_norm, f, crease_deg=42.0)  # (F, 3, 3)
    tri_pos = v_norm[f]  # (F, 3, 3)
    tri_col = np.repeat(c[:, None, :3], 3, axis=1).astype(np.float32, copy=False)  # (F, 3, 3)

    n_tris = len(f)
    interleaved = np.empty((n_tris, 3, 9), dtype=np.float32)
    interleaved[:, :, 0:3] = tri_pos
    interleaved[:, :, 3:6] = normals
    interleaved[:, :, 6:9] = tri_col
    vbytes = np.ascontiguousarray(interleaved.reshape(-1, 9), dtype=np.float32).tobytes()

    rot_cm = _build_rotation_mat4(yaw_deg, pitch_deg)
    # Margin 0.74 matches _project_iso's 0.37*px radius in [-1, 1] clip space
    uniform_bytes = rot_cm.tobytes() + struct.pack(
        "<8f",
        0.74,   # proj.x
        0.74,   # proj.y
        0.02,   # proj.z (slight upward offset above ground contact shadow)
        0.22,   # proj.w (depth range scaling into [0.02, 0.98])
        float(roughness),
        float(metalness),
        0.85,   # aoStrength
        1.10,   # exposure
    )

    with _LOCK:
        try:
            vbuf = device.create_buffer_with_data(data=vbytes, usage=wgpu.BufferUsage.VERTEX)
            ubuf = device.create_buffer_with_data(data=uniform_bytes, usage=wgpu.BufferUsage.UNIFORM)
            bind_group = device.create_bind_group(
                layout=bgl,
                entries=[{"binding": 0, "resource": {"buffer": ubuf, "offset": 0, "size": len(uniform_bytes)}}],
            )

            msaa_tex = device.create_texture(
                size=(size, size, 1),
                mip_level_count=1,
                sample_count=4,
                dimension=wgpu.TextureDimension.d2,
                format=wgpu.TextureFormat.rgba8unorm,
                usage=wgpu.TextureUsage.RENDER_ATTACHMENT,
            )
            resolve_tex = device.create_texture(
                size=(size, size, 1),
                mip_level_count=1,
                sample_count=1,
                dimension=wgpu.TextureDimension.d2,
                format=wgpu.TextureFormat.rgba8unorm,
                usage=wgpu.TextureUsage.RENDER_ATTACHMENT | wgpu.TextureUsage.COPY_SRC,
            )
            depth_tex = device.create_texture(
                size=(size, size, 1),
                mip_level_count=1,
                sample_count=4,
                dimension=wgpu.TextureDimension.d2,
                format=wgpu.TextureFormat.depth24plus,
                usage=wgpu.TextureUsage.RENDER_ATTACHMENT,
            )

            encoder = device.create_command_encoder()
            rpass = encoder.begin_render_pass(
                color_attachments=[
                    {
                        "view": msaa_tex.create_view(),
                        "resolve_target": resolve_tex.create_view(),
                        "clear_value": (0.0, 0.0, 0.0, 0.0),
                        "load_op": wgpu.LoadOp.clear,
                        "store_op": wgpu.StoreOp.discard,
                    }
                ],
                depth_stencil_attachment={
                    "view": depth_tex.create_view(),
                    "depth_clear_value": 1.0,
                    "depth_load_op": wgpu.LoadOp.clear,
                    "depth_store_op": wgpu.StoreOp.discard,
                },
            )
            rpass.set_pipeline(pipeline)
            rpass.set_bind_group(0, bind_group)
            rpass.set_vertex_buffer(0, vbuf)
            rpass.draw(n_tris * 3, 1, 0, 0)
            rpass.end()
            device.queue.submit([encoder.finish()])

            raw_mem = device.queue.read_texture(
                {"texture": resolve_tex, "origin": (0, 0, 0)},
                {"bytes_per_row": size * 4, "rows_per_image": size},
                (size, size, 1),
            )
            arr = np.frombuffer(raw_mem, dtype=np.uint8).reshape((size, size, 4)).copy()

            # Explicit cleanup of transient GPU resources
            vbuf.destroy()
            ubuf.destroy()
            msaa_tex.destroy()
            resolve_tex.destroy()
            depth_tex.destroy()
            return Image.fromarray(arr, mode="RGBA")
        except Exception:
            return None
