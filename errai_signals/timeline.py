"""A failure timeline as a self-contained SVG: one lane per suspect message."""

from __future__ import annotations

from html import escape

from .rca import RcaResult

KIND_COLOUR = {
    "silent": "#3355EA",
    "rate_low": "#6B7FEA",
    "rate_high": "#B8860B",
    "novel_bits": "#C2410C",
    "frozen": "#0F766E",
    "stuck_bit": "#7C3AED",
    "new_id": "#BE123C",
}


def render_timeline(result: RcaResult, lanes: int = 6, title: str = "Failure timeline") -> str:
    suspects = result.suspects[:lanes]
    wanted = {s.arb_id for s in suspects}
    episodes = [e for e in result.episodes if e["arb_id"] in wanted]
    if not suspects or not episodes:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="40"><text x="8" y="24">No deviations to show.</text></svg>'
    start = min(min(e["start"] for e in episodes), result.t0) - 2
    end = max(max(e["end"] for e in episodes), result.t0) + 2
    left, top, width, row = 150, 56, 760, 34
    height = top + row * len(suspects) + 70
    scale = width / (end - start)

    def x(t: float) -> float:
        return left + (t - start) * scale

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {left + width + 30} {height}" font-family="Plus Jakarta Sans, system-ui, sans-serif" font-size="12">',
        '<rect width="100%" height="100%" fill="#F7F7F2"/>',
        f'<text x="16" y="28" font-size="15" font-weight="700" fill="#18241D">{escape(title)}</text>',
    ]
    for index, suspect in enumerate(suspects):
        y = top + index * row
        parts.append(f'<line x1="{left}" x2="{left + width}" y1="{y + row - 6}" y2="{y + row - 6}" stroke="#D9DBD0"/>')
        parts.append(
            f'<text x="16" y="{y + 18}" fill="#18241D" font-weight="600">#{index + 1}  0x{suspect.arb_id:X}</text>'
        )
        for episode in (e for e in episodes if e["arb_id"] == suspect.arb_id):
            x0, x1 = x(episode["start"]), max(x(episode["end"]), x(episode["start"]) + 3)
            parts.append(
                f'<rect x="{x0:.1f}" y="{y + 4}" width="{x1 - x0:.1f}" height="18" rx="3" '
                f'fill="{KIND_COLOUR[episode["kind"]]}"><title>0x{episode["arb_id"]:X} {episode["kind"]}</title></rect>'
            )
    axis_y = top + row * len(suspects) + 8
    origin = result.log_start
    for tick in range(int(start), int(end) + 1, max(1, int((end - start) // 8))):
        parts.append(f'<text x="{x(tick):.1f}" y="{axis_y + 16}" text-anchor="middle" fill="#46534B">{tick - origin:.0f}</text>')
    parts.append(f'<text x="{left}" y="{axis_y + 34}" fill="#46534B">seconds into the log</text>')
    parts.append(
        f'<line x1="{x(result.t0):.1f}" x2="{x(result.t0):.1f}" y1="{top - 10}" y2="{axis_y}" stroke="#18241D" stroke-dasharray="4 3"/>'
    )
    parts.append(f'<text x="{x(result.t0) + 4:.1f}" y="{top - 14}" fill="#18241D">failure noticed</text>')
    legend_x = left
    for kind in sorted({e["kind"] for e in episodes}):
        parts.append(f'<rect x="{legend_x + 140}" y="{height - 22}" width="10" height="10" fill="{KIND_COLOUR[kind]}"/>')
        parts.append(f'<text x="{legend_x + 154}" y="{height - 13}" fill="#46534B">{kind}</text>')
        legend_x += 14 + 8 * len(kind) + 18
    parts.append("</svg>")
    return "\n".join(parts)
