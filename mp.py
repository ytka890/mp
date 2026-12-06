from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from PIL import Image, ImageEnhance
import requests


class _MapMeta(type):
    def __str__(cls):
        return cls.render()
class Map(metaclass=_MapMeta):
    DEFAULT_LAT = 55.3547
    DEFAULT_LON = 86.0873

    SIZE_PRESETS = {
        "small": (44, 16),
        "medium": (72, 26),
        "large": (104, 36),
        "auto": None,
    }

    _session = requests.Session()
    _session.headers.update({"User-Agent": "PythonFastTerminalMap/5.0"})
    _session.proxies.update(urllib.request.getproxies())

    _cache_dir = os.path.join(tempfile.gettempdir(), "mp_fast_cache")
    os.makedirs(_cache_dir, exist_ok=True)
    _loc_cache = None

    @classmethod
    def _get_os_locator(cls):
        ps_script = (
            "[Windows.Devices.Geolocation.Geolocator,Windows.Devices.Geolocation,ContentType=WindowsRuntime] > $null;"
            "$loc = New-Object Windows.Devices.Geolocation.Geolocator;"
            "$loc.DesiredAccuracyInMeters = 20;"
            "$op = $loc.GetGeopositionAsync();"
            "$sw = [Diagnostics.Stopwatch]::StartNew();"
            "while ($op.Status -eq 'Started' -and $sw.ElapsedMilliseconds -lt 2200) { Start-Sleep -Milliseconds 80 };"
            "if ($op.Status -eq 'Completed') {"
            "  $p = $op.GetResults().Coordinate.Point.Position;"
            "  $acc = [int]$op.GetResults().Coordinate.Accuracy;"
            "  $inv = [System.Globalization.CultureInfo]::InvariantCulture;"
            "  Write-Output ($p.Latitude.ToString('F6',$inv) + ',' + $p.Longitude.ToString('F6',$inv) + ',' + $acc)"
            "}"
        )
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_script],
                timeout=3,
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if out.count(",") == 2:
                lat_s, lon_s, acc_s = out.split(",")
                return (
                    float(lat_s),
                    float(lon_s),
                    f"Локатор Windows (±{acc_s} м)",
                )
        except Exception:
            pass
        return None

    @classmethod
    def _detect_location(cls):
        if cls._loc_cache is not None:
            return cls._loc_cache

        os_pos = cls._get_os_locator()
        if os_pos:
            cls._loc_cache = os_pos
            return os_pos

        try:
            resp = cls._session.get("https://ipwho.is", timeout=2.5)
            data = resp.json()
            if data.get("latitude") and data.get("longitude"):
                res = (
                    float(data["latitude"]),
                    float(data["longitude"]),
                    f"{data.get('city', 'Кемерово')} (по IP)",
                )
                cls._loc_cache = res
                return res
        except Exception:
            pass

        cls._loc_cache = (
            cls.DEFAULT_LAT,
            cls.DEFAULT_LON,
            "Кемерово (по умолчанию)",
        )
        return cls._loc_cache

    @classmethod
    def _reverse_geocode(cls, lat, lon):
        key = f"geo_{lat:.5f}_{lon:.5f}"
        cache_path = os.path.join(cls._cache_dir, f"{key}.txt")
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                return f.read()

        url = (
            "https://"
            + "nominatim.openstreetmap.org"
            + f"/reverse?format=jsonv2&lat={lat}&lon={lon}&zoom=18&addressdetails=1"
        )
        try:
            resp = cls._session.get(
                url, headers={"Accept-Language": "ru"}, timeout=3
            )
            if resp.status_code == 200:
                addr = resp.json().get("address", {})
                road = (
                    addr.get("road")
                    or addr.get("pedestrian")
                    or addr.get("suburb")
                    or ""
                )
                house = addr.get("house_number", "")
                district = addr.get("city_district") or addr.get("suburb") or ""
                city = addr.get("city") or addr.get("town") or ""
                street_str = f"{road}, {house}" if (road and house) else road
                parts = [p for p in (city, district, street_str) if p]
                if parts:
                    result = " • ".join(parts)
                    with open(cache_path, "w", encoding="utf-8") as f:
                        f.write(result)
                    return result
        except Exception:
            pass
        return "Адрес не определён"

    @classmethod
    def _download_single_tile(cls, args):
        """Скачивает один тайл из кэша на диске или с CDN."""
        zoom, tx, ty, dx, dy = args
        tile_path = os.path.join(cls._cache_dir, f"t_{zoom}_{tx}_{ty}.png")

        if os.path.exists(tile_path):
            try:
                return dx, dy, Image.open(tile_path).convert("RGB")
            except Exception:
                pass

        urls = [
            "https://"
            + "https://cartocdn.com"
            + f"/rastertiles/voyager/{zoom}/{tx}/{ty}.png",
            "https://"
            + "tile.openstreetmap.org"
            + f"/{zoom}/{tx}/{ty}.png",
        ]
        for url in urls:
            try:
                resp = cls._session.get(url, timeout=4)
                if resp.status_code == 200:
                    with open(tile_path, "wb") as f:
                        f.write(resp.content)
                    return (
                        dx,
                        dy,
                        Image.open(BytesIO(resp.content)).convert("RGB"),
                    )
            except Exception:
                continue
        return dx, dy, None


    @staticmethod
    def _deg2num(lat_deg, lon_deg, zoom):
        lat_rad = math.radians(lat_deg)
        n = 2.0**zoom
        x_exact = (lon_deg + 180.0) / 360.0 * n
        y_exact = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
        xtile = int(x_exact)
        ytile = int(y_exact)
        return xtile, ytile, x_exact - xtile, y_exact - ytile



    @classmethod
    def _fetch_centered_map(cls, lat, lon, zoom):
        """Параллельно скачивает 9 тайлов в 9 потоков и склеивает их."""
        cx, cy, x_frac, y_frac = cls._deg2num(lat, lon, zoom)
        tasks = [
            (zoom, cx + dx, cy + dy, dx, dy)
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
        ]

        canvas = Image.new("RGB", (768, 768), (242, 239, 233))
        loaded_any = False

        with ThreadPoolExecutor(max_workers=9) as pool:
            for dx, dy, tile in pool.map(cls._download_single_tile, tasks):
                if tile is not None:
                    canvas.paste(tile, ((dx + 1) * 256, (dy + 1) * 256))
                    loaded_any = True

        if not loaded_any:
            return None

        center_px_x = int(256 + x_frac * 256)
        center_px_y = int(256 + y_frac * 256)
        half = 190
        cropped = canvas.crop(
            (
                center_px_x - half,
                center_px_y - half,
                center_px_x + half,
                center_px_y + half,
            )
        )

        cropped = ImageEnhance.Contrast(cropped).enhance(1.35)
        cropped = ImageEnhance.Color(cropped).enhance(1.4)
        return cropped

    @classmethod
    def _resolve_dimensions(cls, size, width, height):
        if width is not None and height is not None:
            return max(20, int(width)), max(10, int(height))

        if isinstance(size, tuple) and len(size) == 2:
            return max(20, int(size[0])), max(10, int(size[1]))

        if size == "auto":
            term_cols = shutil.get_terminal_size((80, 24)).columns
            w = max(36, min(120, term_cols - 4))
            h = max(14, int(w * 0.36))
            return w, h

        preset = cls.SIZE_PRESETS.get(str(size).lower(), (72, 26))
        w = width if width is not None else preset[0]
        h = height if height is not None else preset[1]
        return max(20, int(w)), max(10, int(h))

    @classmethod
    def render(
        cls,
        lat=None,
        lon=None,
        zoom=17,
        size="medium",
        width=None,
        height=None,
    ):
        if lat is None or lon is None:
            lat, lon, source = cls._detect_location()
        else:
            lat, lon = float(lat), float(lon)
            source = "Введённые координаты"

        w, h = cls._resolve_dimensions(size, width, height)

        # Параллельно запрашиваем карту и адрес
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_img = pool.submit(cls._fetch_centered_map, lat, lon, zoom)
            f_addr = pool.submit(cls._reverse_geocode, lat, lon)
            img = f_img.result()
            address_text = f_addr.result()

        border_top = "╔" + "═" * w + "╗"
        border_bot = "╚" + "═" * w + "╝"
        lines = [
            f"Локация: {source} ({lat:.6f}, {lon:.6f}) | Масштаб: z{zoom} | Размер: {w}x{h}",
            border_top,
        ]

        if img is None:
            lines.append(f"║ {'Не удалось загрузить карту':<{w-2}} ║")
            lines.append(border_bot)
            return "\n".join(lines)

        px_height = h * 2
        resized = img.resize((w, px_height), Image.Resampling.BILINEAR)
        raw = resized.tobytes()

        pin_x = w // 2
        pin_y = px_height // 2
        reset = "\033[0m"
        row_stride = w * 3

        for row in range(h):
            y_top = row * 2
            top_offset = y_top * row_stride
            bot_offset = (y_top + 1) * row_stride
            row_chars = ["║"]

            for x in range(w):
                idx1 = top_offset + x * 3
                idx2 = bot_offset + x * 3
                r1, g1, b1 = raw[idx1], raw[idx1 + 1], raw[idx1 + 2]
                r2, g2, b2 = raw[idx2], raw[idx2 + 1], raw[idx2 + 2]

                dist = math.hypot(x - pin_x, (y_top - pin_y) / 2.0)
                if dist < 1.0:
                    r1 = r2 = 255
                    g1 = g2 = 105
                    b1 = b2 = 0
                elif dist < 1.9:
                    r1 = g1 = b1 = 255
                    r2 = g2 = b2 = 255

                row_chars.append(
                    f"\033[38;2;{r1};{g1};{b1}m\033[48;2;{r2};{g2};{b2}m▀"
                )

            row_chars.append(f"{reset}║")
            lines.append("".join(row_chars))

        lines.append(border_bot)
        lines.append(f"📍 Точный адрес: {address_text}")
        return "\n".join(lines)

    @classmethod
    def interactive(cls):
        """Интерактивный ввод координат и мгновенная смена размера/масштаба."""
        print("=== НАСТРОЙКА КАРТЫ ===")
        raw_coords = input(
            "Введите координаты через запятую или пробел (Enter — автоопределение): "
        ).strip()

        lat, lon = None, None
        if raw_coords:
            parts = re.split(r"[,;\s]+", raw_coords)
            if len(parts) >= 2:
                try:
                    lat = float(parts[0])
                    lon = float(parts[1])
                except ValueError:
                    print("Неверный формат координат, использую автоопределение.")

        size_choice = (
            input(
                "Размер карты [small / medium / large / auto или ШИРИНАxВЫСОТА, например 90x30] (Enter = medium): "
            )
            .strip()
            .lower()
        )

        width, height, preset = None, None, "medium"
        if "x" in size_choice or "х" in size_choice:
            dims = re.split(r"[xх]", size_choice)
            if len(dims) == 2 and dims[0].isdigit() and dims[1].isdigit():
                width, height = int(dims[0]), int(dims[1])
        elif size_choice in cls.SIZE_PRESETS:
            preset = size_choice

        zoom = 17
        while True:
            print(
                "\n"
                + cls.render(
                    lat=lat,
                    lon=lon,
                    zoom=zoom,
                    size=preset,
                    width=width,
                    height=height,
                )
            )
            cmd = (
                input(
                    "\nКоманды: [+] приблизить  [-] отдалить  [s/m/l/a] размер  [c] новые координаты  [q] выход: "
                )
                .strip()
                .lower()
            )

            if cmd == "+":
                zoom = min(18, zoom + 1)
            elif cmd == "-":
                zoom = max(12, zoom - 1)
            elif cmd == "s":
                preset, width, height = "small", None, None
            elif cmd == "m":
                preset, width, height = "medium", None, None
            elif cmd == "l":
                preset, width, height = "large", None, None
            elif cmd == "a":
                preset, width, height = "auto", None, None
            elif cmd == "c":
                return cls.interactive()
            elif cmd == "q":
                break
