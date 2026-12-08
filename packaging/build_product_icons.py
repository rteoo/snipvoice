"""Build SnipVoice's desktop icon containers from the Teô renderer's PNGs."""

import argparse
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
TILE_BOX = (32, 32, 992, 992)


def read_master(path):
    with Image.open(path) as image:
        if image.size != (1024, 1024) or image.mode != "RGBA" or image.getchannel("A").getextrema() != (0, 255):
            raise ValueError(f"Expected a transparent 1024 px Teô master: {path.name}")
        return image.copy()


def mac_canvas(master):
    canvas = Image.new("RGBA", (1024, 1024))
    canvas.paste(master.resize((880, 880), Image.Resampling.LANCZOS), (72, 72))
    return canvas


def build_icons(masters):
    full = read_master(masters / "snipvoice-icon.png")
    small = read_master(masters / "snipvoice-icon-small.png")
    source = ROOT / "source"
    tauri = ROOT / "desktop" / "src-tauri" / "icons"
    full.save(source / "snipvoice-icon.png")
    full.save(tauri / "icon.png")

    # Fill the Windows slots and use the heavier drawing through 32 px.
    frames = [
        (small if size <= 32 else full).crop(TILE_BOX).resize((size, size), Image.Resampling.LANCZOS)
        for size in WINDOWS_SIZES
    ]
    for destination in (source / "snipvoice.ico", tauri / "icon.ico"):
        frames[-1].save(destination, sizes=[frame.size for frame in frames], append_images=frames[:-1])

    mac_small = mac_canvas(small)
    mac_canvas(full).save(source / "snipvoice.icns", append_images=[
        mac_small.resize((size, size), Image.Resampling.LANCZOS) for size in (32, 64)
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("masters", type=Path, help="Output directory from the Teô product icon renderer")
    build_icons(parser.parse_args().masters)


if __name__ == "__main__":
    main()
