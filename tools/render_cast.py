#!/usr/bin/env python3
"""Turn an asciinema recording into an mp4.

The cast is the real session: the frames are the terminal as it actually looked
at the times it actually looked that way. This only draws them, so the video can
be watched without a terminal.
"""
import json
import os
import re
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

MONO = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf'
MONO_BOLD = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf'
BG = (13, 17, 23)
FG = (230, 237, 243)
ACCENT = (63, 185, 80)
DIM = (139, 148, 158)
SGR = re.compile(r'\x1b\[([0-9;]*)m')


def parse(path):
    lines = open(path).read().splitlines()
    header = json.loads(lines[0])
    events = [json.loads(l) for l in lines[1:] if l.strip()]
    return header, events


def screen_of(events, width, height):
    """Replay the cast: a list of (time, rows, emphasis) as the screen looked."""
    rows = [[' '] * width for _ in range(height)]
    bold = [[False] * width for _ in range(height)]
    y = x = 0
    state = False
    frames = [(0.0, rows, bold, y, x)]

    def apply(text, t):
        nonlocal rows, bold, y, x, state
        i = 0
        while i < len(text):
            m = SGR.match(text, i)
            if m:
                codes = [int(c) for c in m.group(1).split(';') if c != ''] or [0]
                for c in codes:
                    if c == 0:
                        state = False
                    elif c == 1:
                        state = True
                i = m.end()
                continue
            ch = text[i]
            i += 1
            if ch == '\r':
                x = 0
            elif ch == '\n':
                y += 1
                x = 0
                if y >= height:
                    rows.pop(0)
                    bold.pop(0)
                    rows.append([' '] * width)
                    bold.append([False] * width)
                    y = height - 1
            elif ch == '\b':
                x = max(0, x - 1)
            elif ch == '\x1b':
                # drop a whole escape sequence we do not handle
                m2 = re.match(r'\x1b\[[0-9;?]*[A-Za-z]', text[i - 1:])
                if m2:
                    i = i - 1 + m2.end()
            else:
                if x >= width:
                    x = 0
                    y += 1
                    if y >= height:
                        rows.pop(0)
                        bold.pop(0)
                        rows.append([' '] * width)
                        bold.append([False] * width)
                        y = height - 1
                rows[y][x] = ch
                bold[y][x] = state
                x += 1
        frames.append((t, [r[:] for r in rows], [b[:] for b in bold], y, x))

    for t, _kind, text in events:
        apply(text, t)
    return frames


def draw(frame, width, height, cw, ch, font, font_bold):
    _t, rows, bold, cy, cx = frame
    img = Image.new('RGB', (width * cw + 40, height * ch + 40), BG)
    d = ImageDraw.Draw(img)
    for y, row in enumerate(rows):
        line = ''.join(row).rstrip()
        if not line:
            continue
        # draw in runs of the same emphasis so bold headers stand out
        x = 0
        while x < len(line):
            start = x
            emph = bold[y][x] if x < len(bold[y]) else False
            while x < len(line) and (bold[y][x] if x < len(bold[y]) else False) == emph:
                x += 1
            d.text((20 + start * cw, 20 + y * ch), line[start:x],
                   font=font_bold if emph else font, fill=ACCENT if emph else FG)
    # a cursor block, so it looks like a terminal
    d.rectangle([20 + cx * cw, 20 + cy * ch, 20 + cx * cw + cw - 2, 20 + cy * ch + ch - 3],
                fill=(88, 166, 255) if (cy, cx) != (0, 0) else BG)
    return img


def main():
    cast = sys.argv[1] if len(sys.argv) > 1 else 'demo/demo.cast'
    out = sys.argv[2] if len(sys.argv) > 2 else 'demo/stack-point-demo.mp4'
    header, events = parse(cast)
    width, height = header.get('width', 100), header.get('height', 34)
    frames = screen_of(events, width, height)
    size = 15
    cw, ch = 9, 18
    font = ImageFont.truetype(MONO, size)
    font_bold = ImageFont.truetype(MONO_BOLD, size)
    tmp = '/tmp/frames'
    os.makedirs(tmp, exist_ok=True)
    for f in os.listdir(tmp):
        os.remove(os.path.join(tmp, f))
    listing = []
    for i, frame in enumerate(frames):
        img = draw(frame, width, height, cw, ch, font, font_bold)
        path = os.path.join(tmp, 'f%04d.png' % i)
        img.save(path)
        nxt = frames[i + 1][0] if i + 1 < len(frames) else frame[0] + 2.0
        dur = max(0.12, nxt - frame[0])
        listing.append("file '%s'\nduration %.3f" % (path, dur))
    listing.append("file '%s'\nduration 2.0" % os.path.join(tmp, 'f%04d.png' % (len(frames) - 1)))
    open('/tmp/frames/list.txt', 'w').write('\n'.join(listing) + '\n')
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
                    '-i', '/tmp/frames/list.txt', '-vf', 'fps=12,format=yuv420p',
                    '-c:v', 'libx264', '-preset', 'veryfast', out], check=True)
    print('wrote', out, '%.1fs' % events[-1][0])


if __name__ == '__main__':
    main()
