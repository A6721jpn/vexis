import sys
from pathlib import Path

import pandas as pd


def parse_rigid_body_data(log_path):
    """
    Parse rigid body data file via streaming line iteration and return DataFrame for plotting.

    Args:
        log_path: Path to the rigid body data file.

    Returns:
        DataFrame with columns ['Time', 'RB_ID', 'Disp_Z', 'Force_Z', 'Stroke', 'Reaction_Force']
        or None if parsing fails.
    """
    data_rows = []
    current_time = None

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("*Time") or line.startswith("Time"):
                    eq_idx = line.find("=")
                    if eq_idx != -1:
                        try:
                            current_time = float(line[eq_idx + 1 :])
                        except ValueError:
                            pass
                elif line.startswith("*Data") or line.startswith("Data"):
                    data_line = next(f, None)
                    if data_line is not None and current_time is not None:
                        parts = data_line.split()
                        if len(parts) >= 3:
                            try:
                                data_rows.append(
                                    (
                                        current_time,
                                        int(parts[0]),
                                        float(parts[1]),
                                        float(parts[2]),
                                    )
                                )
                            except ValueError:
                                pass
    except Exception as e:
        print(f"Error reading {log_path}: {e}")
        return None

    if not data_rows:
        print(f"No data parsed from {log_path}.")
        return None

    df = pd.DataFrame(data_rows, columns=["Time", "RB_ID", "Disp_Z", "Force_Z"])

    # Stroke = Initial Z - Current Z (Assuming pressing down from positive Z)
    initial_z = df["Disp_Z"].iloc[0]
    df["Stroke"] = initial_z - df["Disp_Z"]
    df["Reaction_Force"] = -1.0 * df["Force_Z"]

    return df


def process_log(log_path, output_dir):
    """Process rigid body data and generate CSV + PNG outputs using thread-safe OO Matplotlib."""
    df = parse_rigid_body_data(log_path)
    if df is None:
        return

    out_dir = Path(output_dir)
    out_dir.mkdir(exist_ok=True, parents=True)
    csv_path = out_dir / "force_displacement.csv"
    df[["Time", "Stroke", "Reaction_Force", "Disp_Z", "Force_Z"]].to_csv(
        csv_path, index=False
    )
    print(f"Saved CSV: {csv_path}")

    # Lazy, thread-safe OO Agg rendering (avoids importing pyplot or mutating global rcParams)
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(10, 6), facecolor="#0B0F14", dpi=100)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    ax.set_facecolor("#0B0F14")
    ax.tick_params(colors="#6F8098")
    for spine in ax.spines.values():
        spine.set_color("#243244")
    ax.xaxis.label.set_color("#EAF2FF")
    ax.yaxis.label.set_color("#EAF2FF")
    ax.title.set_color("#EAF2FF")

    ax.plot(
        df["Stroke"].to_numpy(),
        df["Reaction_Force"].to_numpy(),
        marker="o",
        color="#2EE7FF",
        markeredgecolor="white",
        markersize=4,
        linewidth=2,
        label="KEYCAP Reaction",
    )

    job_name = Path(log_path).stem
    ax.set_title(job_name, color="#EAF2FF", fontsize=12, fontweight="bold")
    ax.set_xlabel("Stroke (mm)", fontsize=10)
    ax.set_ylabel("Reaction Force (N)", fontsize=10)
    ax.grid(True, linestyle="--", alpha=0.5, color="#243244")
    ax.legend(facecolor="#141E2A", edgecolor="#243244", labelcolor="#EAF2FF")

    png_path = out_dir / "force_displacement.png"
    fig.savefig(png_path, dpi=100, bbox_inches="tight", facecolor=fig.get_facecolor())
    print(f"Saved Graph: {png_path}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: <log> <out_dir>")
        sys.exit(1)
    process_log(sys.argv[1], sys.argv[2])
