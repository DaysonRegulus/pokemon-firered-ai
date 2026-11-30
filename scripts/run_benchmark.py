"""
Continuous Reinforcement Learning Benchmark: DQN (QR-DQN + PER) vs PPO
with Random Network Distillation (RND) and Dynamic Curriculum Horizon.

Alternating Generation Schedule:
- Gen 1: QR-DQN (4,096 steps) -> PPO (4,096 steps)
- Beyond Gen 1: Dynamic Curriculum formula:
    dynamic_steps = round((MIN_TIMESTEPS + lifetime * GROWTH_RATE) / 2048) * 2048
    with MIN_TIMESTEPS=4096, GROWTH_RATE=0.05.
- State Persistence:
    * QR-DQN: Models, optimizers, and Prioritized Replay Buffer (PER) transitions/priorities
    * PPO: Policy, optimizer, and cumulative num_timesteps
    * RND: Predictor, target, optimizer, and running normalization statistics
- Visual Evidence:
    * Per-generation MP4 and GIF swarm comparison animations
    * Stitched chronological video across generations
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple
import cv2

# Force UTF-8 encoding and unbuffered output on standard streams
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))


def compute_dynamic_timesteps(
    lifetime_steps: int,
    min_steps: int = 4096,
    growth_rate: float = 0.025,
    quantize: int = 2048
) -> int:
    """Computes quantized dynamic curriculum training timesteps."""
    raw = min_steps + (lifetime_steps * growth_rate)
    quantized = int(round(raw / quantize) * quantize)
    return max(quantize, quantized)


def parse_args():
    parser = argparse.ArgumentParser(description="Continuous DQN vs PPO Benchmark with RND & Dynamic Curriculum")
    parser.add_argument(
        "--generations", "-g",
        type=int,
        default=5,
        help="Number of additional generations to run relative to current state (default: 5)"
    )
    parser.add_argument(
        "--target-generation", "--target-gen", "--until-generation",
        type=int,
        default=None,
        help="Absolute target generation milestone to run until (overrides relative --generations)"
    )
    parser.add_argument("--num-envs", type=int, default=8, help="Number of parallel environments (default: 8)")
    parser.add_argument("--n-stack", type=int, default=4, help="Number of stacked grayscale frames (default: 4)")
    parser.add_argument("--min-timesteps", type=int, default=4096, help="Base minimum timesteps for Gen 1 (default: 4096)")
    parser.add_argument("--growth-rate", type=float, default=0.025, help="Dynamic curriculum growth rate (default: 0.025 = 2.5%%)")
    parser.add_argument("--quantize", type=int, default=2048, help="Step quantization quantum (default: 2048)")
    parser.add_argument("--buffer-size", type=int, default=50_000, help="QR-DQN replay buffer size (default: 50,000)")
    parser.add_argument("--states", type=str, default=None, help="Optional comma-separated save states for curriculum mix")
    parser.add_argument("--checkpoint-dir", type=str, default="checkpoints/benchmark_rnd_curriculum", help="Checkpoints directory")
    parser.add_argument("--log-dir", type=str, default="logs/benchmark_rnd_curriculum", help="TensorBoard logs directory")
    parser.add_argument("--visual-dir", type=str, default="visual_evidence/benchmark_rnd_curriculum", help="Visual evidence directory")
    parser.add_argument("--device", type=str, default="auto", help="Compute device (auto/cuda/cpu)")
    parser.add_argument("--ent-coef", type=float, default=0.08, help="Entropy coefficient for PPO (default: 0.08)")
    parser.add_argument("--epsilon-start", type=float, default=1.0, help="Initial exploration rate for QR-DQN (default: 1.0)")
    parser.add_argument("--epsilon-end", type=float, default=0.20, help="Final exploration rate / epsilon-floor for QR-DQN (default: 0.20)")
    parser.add_argument("--epsilon-decay-steps", type=int, default=5_000_000, help="Epsilon decay steps for QR-DQN (default: 5,000,000)")
    parser.add_argument("--render-every", type=int, default=1, help="Render MP4 swarm video every N generations (default: 1)")
    parser.add_argument("--algos", type=str, default="QRDQN,PPO", help="Comma-separated algorithms to run (default: QRDQN,PPO; e.g. PPO for pure PPO)")
    parser.add_argument("--no-stitch", action="store_true", help="Skip compiling stitched chronological master MP4 video")
    parser.add_argument("--fresh", action="store_true", help="Force fresh benchmark start, ignoring existing benchmark_state.json")
    parser.add_argument("--no-render", action="store_true", help="Disable per-generation swarm rendering and video stitching")
    return parser.parse_args()


def load_state(state_file: Path) -> Dict:
    """Loads benchmark execution state."""
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARN] Failed to read state file {state_file}: {e}")
    return {
        "last_completed_generation": 0,
        "completed_runs": {},  # key: f"gen{g}_{algo}" -> metrics dict
        "qrdqn_lifetime_steps": 0,
        "ppo_lifetime_steps": 0,
        "history": [],
    }


def save_state(state_file: Path, state: Dict):
    """Saves benchmark execution state atomically."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temp_file = state_file.with_suffix(".tmp")
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    temp_file.replace(state_file)


def render_generation_swarm(
    checkpoint_dir: Path,
    visual_dir: Path,
    gen: int,
    num_envs: int = 8,
    active_algos: Optional[List[str]] = None,
) -> Optional[Path]:
    """Renders swarm trajectory animation for active algorithm(s) at 60 FPS (4x real-time game speed)."""
    try:
        from pokefirered.visualization import SwarmRenderer
    except ImportError:
        print("[WARN] Could not import SwarmRenderer, skipping visual rendering.")
        return None

    algos = active_algos or ["QRDQN", "PPO"]
    trajectories_by_condition = {}
    palette = {}
    legend = []
    group_tiles = {}

    algo_configs = {
        "QRDQN": ("QRDQN_RND", (50, 230, 80), "QR-DQN RND"),
        "PPO": ("PPO_RND", (0, 210, 255), "PPO RND"),
    }

    for algo in algos:
        if algo not in algo_configs:
            continue
        cond_key, color, label_prefix = algo_configs[algo]
        prefix = f"PokemonFireRed-GBA-{algo}-RND-{num_envs}env_gen{gen:03d}"
        traj_file = checkpoint_dir / f"{prefix}_trajectories.json"
        sum_file = checkpoint_dir / f"{prefix}_summary.json"
        if not traj_file.exists():
            print(f"[WARN] Missing trajectory file for {algo} Gen {gen} ({traj_file.name}). Cannot render swarm.")
            return None
        with open(traj_file, "r", encoding="utf-8") as f:
            trajectories_by_condition[cond_key] = json.load(f)
        tiles = 0
        if sum_file.exists():
            with open(sum_file, "r", encoding="utf-8") as f:
                tiles = json.load(f).get("unique_tiles", 0)
        palette[cond_key] = color
        legend.append((cond_key, f"{label_prefix} ({tiles} tiles)"))
        group_tiles[cond_key] = tiles

    if not trajectories_by_condition:
        return None

    is_ppo_only = algos == ["PPO"]
    title = (
        f"POKEMON FIRERED: GENERATION {gen} SWARM (PURE PPO + RND)"
        if is_ppo_only
        else f"POKEMON FIRERED: GENERATION {gen} SWARM (QR-DQN vs PPO)"
    )
    video_name = f"ppo_pure_rnd_gen{gen:03d}.mp4" if is_ppo_only else f"benchmark_rnd_curriculum_gen{gen:03d}.mp4"

    renderer = SwarmRenderer(viewport_w=760, viewport_h=480)
    video_path = visual_dir / video_name

    renderer.generate_timelapse(
        trajectories_by_gen=trajectories_by_condition,
        output_video_path=video_path,
        fps=60,  # 60 FPS = 4x real-time GBA game speed (with 4-frame skip)
        trail_length=14,
        custom_palette=palette,
        custom_title=title,
        custom_legend=legend,
        group_tiles=group_tiles,
    )
    print(f"[SWARM] Generated Gen {gen} video: {video_path}")
    return video_path


def stitch_generation_videos(video_paths: List[Path], output_path: Path):
    """Stitches multiple generation MP4 videos into a single chronological timeline."""
    valid_videos = [p for p in video_paths if p.exists() and p.stat().st_size > 0]
    if not valid_videos:
        return
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cap0 = cv2.VideoCapture(str(valid_videos[0]))
    fps = cap0.get(cv2.CAP_PROP_FPS) or 60.0
    w = int(cap0.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap0.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap0.release()

    fourcc = cv2.VideoWriter_fourcc(*'mp4v')
    out = cv2.VideoWriter(str(output_path), fourcc, fps, (w, h))

    total_frames = 0
    for v_path in valid_videos:
        cap = cv2.VideoCapture(str(v_path))
        while True:
            ret, frame = cap.read()
            if not ret or frame is None:
                break
            out.write(frame)
            total_frames += 1
        cap.release()

    out.release()
    print(f"[STITCH] Stitched {len(valid_videos)} video segments into: {output_path} ({total_frames} frames)")


def generate_report(checkpoint_dir: Path, history: List[Dict], state: Dict):
    """Compiles and updates the comprehensive Markdown benchmark report."""
    report_file = checkpoint_dir / "BENCHMARK_RND_CURRICULUM_REPORT.md"

    header = [
        "# Continuous Reinforcement Learning Benchmark: QR-DQN vs PPO",
        "## RND Exploration & Dynamic Curriculum Progression",
        f"\n**Last Updated:** {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **Cumulative QR-DQN Lifetime:** {state.get('qrdqn_lifetime_steps', 0):,} environment steps",
        f"- **Cumulative PPO Lifetime:**    {state.get('ppo_lifetime_steps', 0):,} environment steps",
        f"- **Completed Generations:**      {state.get('last_completed_generation', 0)}",
        "\n### Generation Progression Matrix\n",
        "| Gen | Algorithm | Steps This Gen | Cumulative Lifetime | SPS | Elapsed (s) | Unique Tiles | Maps | Intrinsic R | Extrinsic R |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for item in history:
        line = (
            f"| **{item.get('generation', 1)}** | "
            f"**{item.get('algo', 'PPO')}** | "
            f"{item.get('timesteps', 0):,} | "
            f"{item.get('cumulative_timesteps', 0):,} | "
            f"{item.get('sps', 0):.1f} | "
            f"{item.get('elapsed_seconds', 0):.1f}s | "
            f"**{item.get('unique_tiles', 0)}** | "
            f"{item.get('unique_maps', 0)} | "
            f"{item.get('intrinsic_reward', 0):.2f} | "
            f"{item.get('extrinsic_reward', 0):.2f} |"
        )
        header.append(line)

    content = "\n".join(header) + "\n"
    with open(report_file, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"[REPORT] Benchmark report updated at: {report_file}")


def main():
    args = parse_args()
    checkpoint_dir = PROJECT_ROOT / args.checkpoint_dir
    log_dir = PROJECT_ROOT / args.log_dir
    visual_dir = PROJECT_ROOT / args.visual_dir

    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    visual_dir.mkdir(parents=True, exist_ok=True)

    state_file = checkpoint_dir / "benchmark_state.json"
    if args.fresh and state_file.exists():
        print("[RESET] Fresh run requested: Archiving previous benchmark state.")
        state_file.unlink()

    state = load_state(state_file)
    last_gen = state["last_completed_generation"]

    if args.target_generation is not None:
        target_generation = args.target_generation
        if target_generation <= last_gen:
            print(f"[BENCHMARK] Target generation {target_generation} already completed (current state: Gen {last_gen}). Nothing to run.")
            return
        run_mode_desc = f"Absolute milestone until Gen {target_generation}"
    else:
        target_generation = last_gen + args.generations
        run_mode_desc = f"Relative increment +{args.generations} generations (until Gen {target_generation})"

    python_exe = sys.executable
    active_algos = [a.strip().upper() for a in args.algos.split(",") if a.strip()]
    render_every = max(1, args.render_every)

    print("\n" + "=" * 80)
    banner_title = (
        " [TRAINING] PURE PPO CONTINUOUS RND & DYNAMIC CURRICULUM"
        if active_algos == ["PPO"]
        else " [BENCHMARK] PPO vs QR-DQN (+ PER) CONTINUOUS RND & DYNAMIC CURRICULUM"
    )
    print(banner_title)
    print(f" Active Algorithms  : {', '.join(active_algos)}")
    print(f" Execution Mode     : {run_mode_desc}")
    print(f" Target Generation  : {target_generation}")
    print(f" Parallel Envs      : {args.num_envs}")
    print(f" Base Minimum Steps : {args.min_timesteps:,} (Gen 1 starting budget)")
    print(f" Growth Rate        : {args.growth_rate * 100:.1f}% of model lifetime")
    print(f" Step Quantization  : {args.quantize:,}")
    print(f" Render Interval    : {'Disabled' if args.no_render else f'Every {render_every} gen(s)'} | Master Stitch: {'Disabled' if args.no_stitch or args.no_render else 'Enabled'}")
    print(f" Checkpoint Dir     : {checkpoint_dir}")
    print(f" Visual Evidence    : {visual_dir}")
    print(f" Current State      : Last completed Gen {last_gen}")
    if "QRDQN" in active_algos:
        print(f" QR-DQN Lifetime    : {state['qrdqn_lifetime_steps']:,} steps")
    if "PPO" in active_algos:
        print(f" PPO Lifetime       : {state['ppo_lifetime_steps']:,} steps")
    print("=" * 80 + "\n")

    rendered_videos = []

    stitched_video = visual_dir / "stitched_chronological_benchmark.mp4"
    if not args.no_render and not args.no_stitch and not stitched_video.exists() and state["last_completed_generation"] > 0:
        print("[STITCH] Stitched master video missing on disk. Compiling from completed generations...")
        all_gen_videos = [visual_dir / f"benchmark_rnd_curriculum_gen{g:03d}.mp4" for g in range(1, state["last_completed_generation"] + 1)]
        stitch_generation_videos(all_gen_videos, stitched_video)

    for gen in range(1, target_generation + 1):
        print(f"\n==================== [GENERATION {gen} / {target_generation}] ====================")
        should_render_gen = (not args.no_render) and (gen % render_every == 0)

        # -------------------------------------------------------------
        # Phase 1: QR-DQN Execution for Generation `gen`
        # -------------------------------------------------------------
        if "QRDQN" in active_algos:
            key_dqn = f"gen{gen}_QRDQN"
            dqn_steps_for_gen = compute_dynamic_timesteps(
                state["qrdqn_lifetime_steps"],
                min_steps=args.min_timesteps,
                growth_rate=args.growth_rate,
                quantize=args.quantize
            )

            if key_dqn in state["completed_runs"]:
                print(f"[RESUME] Skipping QR-DQN Generation {gen}: Already completed in state.")
            else:
                print(f"\n>>> [GEN {gen}] LAUNCHING QR-DQN (+ PER) | Target Steps: {dqn_steps_for_gen:,}")
                cmd_dqn = [
                    python_exe,
                    "-u",
                    str(PROJECT_ROOT / "scripts" / "train.py"),
                    "--algo", "QRDQN",
                    "--exploration", "RND",
                    "--num-envs", str(args.num_envs),
                    "--n-stack", str(args.n_stack),
                    "--buffer-size", str(args.buffer_size),
                    "--timesteps", str(dqn_steps_for_gen),
                    "--generation", str(gen),
                    "--checkpoint-dir", str(args.checkpoint_dir),
                    "--log-dir", str(args.log_dir),
                    "--device", args.device,
                    "--epsilon-start", str(args.epsilon_start),
                    "--epsilon-end", str(args.epsilon_end),
                    "--epsilon-decay-steps", str(args.epsilon_decay_steps),
                ]
                if args.states:
                    cmd_dqn.extend(["--states", args.states])
                if not should_render_gen:
                    cmd_dqn.append("--no-record-trajectories")
                if gen == 1 and state["qrdqn_lifetime_steps"] == 0:
                    cmd_dqn.append("--fresh")

                env_vars = os.environ.copy()
                env_vars["PYTHONPATH"] = str(PROJECT_ROOT / "src")

                proc = subprocess.run(cmd_dqn, cwd=str(PROJECT_ROOT), env=env_vars)
                if proc.returncode != 0:
                    print(f"[ERROR] QR-DQN Generation {gen} failed with exit code {proc.returncode}!")
                    sys.exit(proc.returncode)

                # Read summary output
                summary_dqn = checkpoint_dir / f"PokemonFireRed-GBA-QRDQN-RND-{args.num_envs}env_gen{gen:03d}_summary.json"
                if summary_dqn.exists():
                    with open(summary_dqn, "r", encoding="utf-8") as f:
                        metrics_dqn = json.load(f)
                    state["completed_runs"][key_dqn] = metrics_dqn
                    state["qrdqn_lifetime_steps"] = metrics_dqn.get("cumulative_timesteps", state["qrdqn_lifetime_steps"] + dqn_steps_for_gen)
                    state["history"].append(metrics_dqn)
                    if "PPO" not in active_algos:
                        state["last_completed_generation"] = gen
                    save_state(state_file, state)
                    generate_report(checkpoint_dir, state["history"], state)
                else:
                    print(f"[ERROR] Expected summary file {summary_dqn} not found!")
                    sys.exit(1)

        # -------------------------------------------------------------
        # Phase 2: PPO Execution for Generation `gen`
        # -------------------------------------------------------------
        if "PPO" in active_algos:
            key_ppo = f"gen{gen}_PPO"
            ppo_steps_for_gen = compute_dynamic_timesteps(
                state["ppo_lifetime_steps"],
                min_steps=args.min_timesteps,
                growth_rate=args.growth_rate,
                quantize=args.quantize
            )

            if key_ppo in state["completed_runs"]:
                print(f"[RESUME] Skipping PPO Generation {gen}: Already completed in state.")
            else:
                print(f"\n>>> [GEN {gen}] LAUNCHING PPO | Target Steps: {ppo_steps_for_gen:,}")
                cmd_ppo = [
                    python_exe,
                    "-u",
                    str(PROJECT_ROOT / "scripts" / "train.py"),
                    "--algo", "PPO",
                    "--exploration", "RND",
                    "--num-envs", str(args.num_envs),
                    "--n-stack", str(args.n_stack),
                    "--timesteps", str(ppo_steps_for_gen),
                    "--generation", str(gen),
                    "--checkpoint-dir", str(args.checkpoint_dir),
                    "--log-dir", str(args.log_dir),
                    "--device", args.device,
                    "--ent-coef", str(args.ent_coef),
                ]
                if args.states:
                    cmd_ppo.extend(["--states", args.states])
                if not should_render_gen:
                    cmd_ppo.append("--no-record-trajectories")
                if gen == 1 and state["ppo_lifetime_steps"] == 0:
                    cmd_ppo.append("--fresh")

                env_vars = os.environ.copy()
                env_vars["PYTHONPATH"] = str(PROJECT_ROOT / "src")

                proc = subprocess.run(cmd_ppo, cwd=str(PROJECT_ROOT), env=env_vars)
                if proc.returncode != 0:
                    print(f"[ERROR] PPO Generation {gen} failed with exit code {proc.returncode}!")
                    sys.exit(proc.returncode)

                summary_ppo = checkpoint_dir / f"PokemonFireRed-GBA-PPO-RND-{args.num_envs}env_gen{gen:03d}_summary.json"
                if summary_ppo.exists():
                    with open(summary_ppo, "r", encoding="utf-8") as f:
                        metrics_ppo = json.load(f)
                    state["completed_runs"][key_ppo] = metrics_ppo
                    state["ppo_lifetime_steps"] = metrics_ppo.get("cumulative_timesteps", state["ppo_lifetime_steps"] + ppo_steps_for_gen)
                    state["history"].append(metrics_ppo)
                    state["last_completed_generation"] = gen
                    save_state(state_file, state)
                    generate_report(checkpoint_dir, state["history"], state)
                else:
                    print(f"[ERROR] Expected summary file {summary_ppo} not found!")
                    sys.exit(1)

        # -------------------------------------------------------------
        # Phase 3: Visual Swarm Video Rendering
        # -------------------------------------------------------------
        if should_render_gen:
            video_name = f"ppo_pure_rnd_gen{gen:03d}.mp4" if active_algos == ["PPO"] else f"benchmark_rnd_curriculum_gen{gen:03d}.mp4"
            gen_mp4 = visual_dir / video_name

            is_new_render = False
            if gen_mp4.exists():
                print(f"[SWARM] Gen {gen} video evidence already exists, skipping re-render.")
                gen_video = gen_mp4
            else:
                algo_desc = " + ".join(active_algos)
                print(f"\n>>> [GEN {gen}] RENDERING SWARM VIDEO ({algo_desc})...")
                gen_video = render_generation_swarm(checkpoint_dir, visual_dir, gen, num_envs=args.num_envs, active_algos=active_algos)
                is_new_render = True

            if is_new_render and gen_video and gen_video.exists():
                rendered_videos.append(gen_video)

    # Master timeline compilation at benchmark milestone conclusion
    if not args.no_render and not args.no_stitch and (rendered_videos or not (visual_dir / "stitched_chronological_benchmark.mp4").exists()):
        print("\n>>> COMPILING MASTER CHRONOLOGICAL BENCHMARK TIMELINE...")
        stitched_video = visual_dir / "stitched_chronological_benchmark.mp4"
        all_gen_videos = [visual_dir / f"benchmark_rnd_curriculum_gen{g:03d}.mp4" for g in range(1, state["last_completed_generation"] + 1)]
        stitch_generation_videos(all_gen_videos, stitched_video)

    print("\n" + "=" * 80)
    print(" [BENCHMARK COMPLETE] ALL GENERATIONS SUCCESSFULLY EXECUTED!")
    print(f" Summary Report:    {checkpoint_dir / 'BENCHMARK_RND_CURRICULUM_REPORT.md'}")
    print(f" Research Chronicle: {PROJECT_ROOT / 'RESEARCH_CHRONICLE.md'}")
    print("=" * 80 + "\n")


if __name__ == "__main__":
    main()
