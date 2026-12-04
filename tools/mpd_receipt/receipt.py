"""Receipt B (duck の にっき): a phomemo layout JSON drawn from one play.

Same layout as the W57 sample (local/mpd-receipt-20261204/b-diary.json). Images are
embedded as base64:// PNGs, so the layout is self-contained and can go to `phomemo serve`
over HTTP or to `phomemo print --spec`. Only a serial number identifies the visitor.

The duck's-eye picture is one small frame from pi_stream (64x64 from the real camera; never larger, never stored on
disk except inside the queued layout until it is printed), already turned upright by the
link (--camera-rotate, 90 by default). Without the camera, the pet's face is drawn instead.
"""

from __future__ import annotations

import base64
import io
import json
import os
import time

from PIL import Image, ImageDraw

from tools.mpd_receipt.experience import PLAY_S, Session
from tools.mpd_receipt.mood import GESTURE_LABELS, MOOD_LABELS

PAPER_W = 384
MARGIN = 8
GRAPH_W = PAPER_W - 2 * MARGIN
GRAPH_H = 56
EYE_W, EYE_H = 64, 48  # the pet face is drawn at this shape
EYE_MAX = 64  # dots a side at most (the real camera sends 64x64, though pi_stream asks for 64x48)
DOT = 5  # each camera pixel becomes a 4x4 dot on a 5x5 grid: 64 dots -> 320 px
DEFAULT_QR = "https://github.com/apirrone/Open_Duck_Mini"
BAYER = [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]
MOOD_DOING = {  # how the duck tells it: "とちゅうで びっくり して"
    "happy": "にこにこ", "sleepy": "うとうと", "curious": "きょろきょろ", "surprised": "びっくり",
}  # fmt: skip


def png_source(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "base64://" + base64.b64encode(buf.getvalue()).decode()


def eye_cells(width: int, height: int) -> tuple[int, int]:
    """Dot grid for a picture: its own size, scaled down to fit EYE_MAX x EYE_MAX."""
    scale = min(1.0, EYE_MAX / max(width, height, 1))
    return max(1, round(width * scale)), max(1, round(height * scale))


def dotify(gray: Image.Image, lit_is_black: bool, gain: float = 1.0) -> Image.Image:
    """Grayscale -> 1-bit with the 4x4 Bayer dots of the W57 sample, one dot per camera
    pixel. The shape is kept: at most EYE_MAX cells a side (64x48 -> 320x240, an upright
    48x64 -> 240x320, the real camera's 64x64 -> 320x320, a 256x192 drawing -> 320x240)."""
    w, h = eye_cells(gray.width, gray.height)
    src = gray.convert("L").resize((w, h), Image.BOX)
    if gain != 1.0:
        src = src.point(lambda p: min(255, int(p * gain)))
    out = Image.new("1", (w * DOT, h * DOT), 1)
    draw = ImageDraw.Draw(out)
    for y in range(h):
        for x in range(w):
            threshold = (BAYER[y % 4][x % 4] + 0.5) * 16
            bright = src.getpixel((x, y)) > threshold
            if bright == lit_is_black:
                draw.rectangle((x * DOT, y * DOT, x * DOT + DOT - 2, y * DOT + DOT - 2), fill=0)
    return out


def eye_from_jpeg(jpeg: bytes) -> Image.Image:
    # Bright is inked, like the screen's lit dots (W57 sample: gain 1.6)
    return dotify(Image.open(io.BytesIO(jpeg)), lit_is_black=True, gain=1.6)


def pet_face(pet_sheet: str | None = None) -> Image.Image:
    """The pet's idle frame (Codex pet atlas cell 0, 192x208), or a drawn duck face."""
    if pet_sheet and os.path.isfile(pet_sheet):
        sheet = Image.open(pet_sheet).convert("RGBA")
        cell = sheet.crop((0, 0, 192, 208))
        bg = Image.new("RGBA", cell.size, (255, 255, 255, 255))
        face = Image.alpha_composite(bg, cell).convert("L")
        canvas = Image.new("L", (EYE_W * 4, EYE_H * 4), 255)
        face = face.resize((int(192 * EYE_H * 4 / 208), EYE_H * 4))
        canvas.paste(face, ((canvas.width - face.width) // 2, 0))
        return dotify(canvas, lit_is_black=False)
    canvas = Image.new("L", (EYE_W * 4, EYE_H * 4), 255)
    d = ImageDraw.Draw(canvas)
    d.ellipse((58, 18, 198, 158), fill=60)  # head
    d.ellipse((96, 66, 118, 88), fill=255)
    d.ellipse((140, 66, 162, 88), fill=255)
    d.ellipse((103, 72, 113, 82), fill=0)
    d.ellipse((147, 72, 157, 82), fill=0)
    d.ellipse((104, 104, 156, 134), fill=200)  # beak
    d.line((108, 119, 152, 119), fill=40, width=3)
    return dotify(canvas, lit_is_black=False)


def energy_graph(samples, duration_s: float) -> Image.Image:
    img = Image.new("1", (GRAPH_W, GRAPH_H), 1)
    d = ImageDraw.Draw(img)
    d.line((0, GRAPH_H - 1, GRAPH_W, GRAPH_H - 1), fill=0)
    if not samples:
        return img
    duration_s = max(duration_s, samples[-1][0], 1.0)
    values = []
    j = 0
    level = samples[0][1]
    for k in range(GRAPH_W):
        t = k / GRAPH_W * duration_s
        while j < len(samples) and samples[j][0] <= t:
            level = level * 0.6 + samples[j][1] * 0.4  # a little smoothing
            j += 1
        values.append(level)
    for k, v in enumerate(values):
        y = int(GRAPH_H - 2 - min(max(v, 0.0), 1.0) * (GRAPH_H - 6))
        for yy in range(y, GRAPH_H - 1):
            if (k + yy) % 2 == 0:
                d.point((k, yy), 0)
        d.point((k, y), 0)
        d.point((k, y - 1), 0)
    return img


def mood_story(session: Session) -> str:
    moods = [m for _, m in session.moods if m]
    if not moods:
        if session.gestures:
            key = max(session.gestures, key=session.gestures.get)
            return f"いっしょに {GESTURE_LABELS[key]} を {session.gestures[key]} かい したよ。"
        return "しずかに みつめあって いたね。"
    first, last = moods[0], moods[-1]
    middle = [m for m in moods[1:-1] if m not in (first, last)]
    if len(set(moods)) == 1:
        return f"ずっと {MOOD_LABELS[first]} きもち だった。"
    # Two lines at most, like the W57 sample
    turn = middle[0] if middle else first
    lead = "とちゅうで" if middle else "はじめは"
    return f"{lead} {MOOD_DOING[turn]} して、さいごは {MOOD_LABELS[last]} きもちに なった。"


def diary_lines(session: Session) -> list[str]:
    hits = len(session.hits)
    first = f"きょう、だれかが {hits} かい パッドを たたいて くれた。" if hits else "きょう、だれかが あいに きて くれた。"
    if session.dist_m >= 0.05:
        last = f"{session.dist_m:.2f} m くらい あるいたよ。"
    elif session.degraded_s > session.duration_s / 2:
        last = "ちょっと おやすみ しながら、め と みみ で こたえたよ。"
    else:
        last = "きょうは くびを ふって あそんだよ。"
    return [first, mood_story(session), last]


def text(content, size, bold=False, align="left"):
    return {"type": "text", "content": content, "font_size": size, "bold": bold, "align": align}


def build_layout(session: Session, number: int, eye: Image.Image, qr: str = DEFAULT_QR,
                 when: float | None = None, caption: str = "duck から みた あなた") -> dict:
    when = session.started_wall if when is None else when
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(when))
    duration = max(round(session.duration_s), 1)
    elements = [
        text("duck の にっき", 14, bold=True, align="center"),
        text(f"{stamp}  No.{number:04d}", 7, align="center"),
        {"type": "separator", "style": "solid"},
        {"type": "image", "source": png_source(eye), "align": "center",
         "width": eye.width},  # printed at its own width: never stretched
        text(caption, 7, align="center"),
        {"type": "spacer", "height": 6},
        *[text(line, 9) for line in diary_lines(session)],
        {"type": "separator", "style": "dashed"},
        text("きもちの たかさ", 8, bold=True),
        {"type": "image", "source": png_source(energy_graph(session.energy, session.duration_s)),
         "align": "center", "width": GRAPH_W},
        {"type": "columns", "columns": [
            {"width": GRAPH_W // 2, "elements": [{"type": "text", "content": "0 びょう", "font_size": 6}]},
            {"width": GRAPH_W // 2, "elements": [
                {"type": "text", "content": f"{duration} びょう", "font_size": 6, "align": "right"}]},
        ]},
        {"type": "separator", "style": "solid"},
        {"type": "qr", "content": qr, "size": 120, "align": "center"},
        {"type": "spacer", "height": 40},
    ]  # fmt: skip
    return {"width": PAPER_W, "margin": {"left": MARGIN, "right": MARGIN}, "elements": elements}


def receipt_for(session: Session, number: int, pet_sheet: str | None = None, qr: str = DEFAULT_QR) -> dict:
    jpeg = session.frame_near(session.duration_s / 2)
    eye = None
    if jpeg is not None:
        try:
            eye = eye_from_jpeg(jpeg)
        except OSError:
            eye = None
    camera = eye is not None
    if eye is None:
        eye = pet_face(pet_sheet)
    layout = build_layout(session, number, eye, qr,
                          caption="duck から みた あなた" if camera else "きょうの duck")
    layout["_meta"] = {"number": number, "camera": camera, "hits": len(session.hits),
                       "dist_m": round(session.dist_m, 2), "ended_by": session.ended_by}
    return layout


def printable(layout: dict) -> dict:
    """The layout without our bookkeeping keys (phomemo ignores unknown keys, but be tidy)."""
    return {k: v for k, v in layout.items() if not k.startswith("_")}


if __name__ == "__main__":  # python -m tools.mpd_receipt.receipt > b.json: a sample layout
    import random

    rng = random.Random(7)
    s = Session(started_wall=time.time())
    t = 0.8
    while t < PLAY_S:
        s.hits.append((round(t, 2), rng.randrange(7), "", True))
        s.energy.append((round(t, 2), rng.uniform(0.2, 1.0)))
        t += rng.uniform(0.6, 2.6)
    s.moods = [(1, "happy"), (20, "surprised"), (45, "sleepy")]
    s.duration_s = PLAY_S
    s.dist_m = 0.0
    print(json.dumps(printable(receipt_for(s, 42)), ensure_ascii=False))
