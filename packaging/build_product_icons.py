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


def light_tile(master):
    """Swap ink and paper for light taskbars; the amber dot keeps its color.

    Ink #0A0A0A and paper #F5F5F5 sum to white, so inverting neutral pixels
    maps one onto the other with their antialiased blends intact.
    """
    pixels = [
        (255 - r, 255 - g, 255 - b, a) if max(r, g, b) - min(r, g, b) <= 16 else (r, g, b, a)
        for r, g, b, a in master.get_flattened_data()
    ]
    light = Image.new("RGBA", master.size)
    light.putdata(pixels)
    return light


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

    # Windows tray only: the light tile blends into a light taskbar the way
    # the ink tile blends into a dark one, so only the glyph stands out.
    light = light_tile(small).crop(TILE_BOX)
    tray = [light.resize((size, size), Image.Resampling.LANCZOS) for size in WINDOWS_SIZES if size <= 32]
    tray[-1].save(source / "snipvoice-tray-light.ico", sizes=[frame.size for frame in tray],
                  append_images=tray[:-1])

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
