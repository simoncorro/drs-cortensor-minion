"""Create an isolated, ready-to-compete copy of this template for a new track.

    python new_track.py my-track [--dest DIR]      (default: ./tracks/my-track)

The copy has its own code, .env.example, data/ (SQLite, locks, heartbeats), logs/, inbox/ and
candidates/, so several tracks can run side by side without sharing any state. Secrets are never copied.
"""
import argparse
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
COPY = ("core", "config", "src", "scripts", "tests", ".gitignore", ".env.example")
STATE = ("data", "logs", "inbox", "candidates")
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.bak", "*.db", "*.corrupt-*", "*.tmp",
                                "test_new_track.py")  # that test imports new_track.py, which stays here
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}

GUIDE = """# Track: {name}

Carpeta aislada: su propio `data/` (SQLite, locks, heartbeats), `logs/`, `inbox/` y `candidates/`.
Se puede correr junto a otros tracks sin compartir estado.

## Empezar (5 minutos)
- `copy .env.example .env` y completar API_KEY, SUBMIT_URL, MARKETS_URL, SOURCE_URLS
- `python scripts/healthcheck.py --check-config`
- `python -m core.runner --dry-run` simula todo el flujo sin red ni escrituras reales
  (`--fixtures archivo.json` para respuestas simuladas propias)
- `powershell scripts/start_daemons.ps1 -Fast` arranca los daemons sin correr los tests
- `python -m core.runner` revisa inbox/ y deja candidates/; `python -m core.runner --live` envía de verdad

## Los 3 archivos a tocar
1. `.env`: credenciales y URLs del track (nunca se versiona).
2. `core/guard.py`: `payload()` y `check()` definen que es un candidato y que campos se envían.
   Si cambias el payload, cambia tambien `PAYLOAD_SCHEMA` en `core/schema.py`
   o todos los envios se descartaran como invalidos.
3. `core/runner.py`: `send()` define URL, headers y cuerpo del POST de este track
   (y `REFUSED` / `HALT` si la API usa otros codigos).

Solo si la API lo exige: `core/watcher.py` (`market_ids()` si el JSON de mercados es distinto).

## Agente autonomo (`src/`, SDK openminion / Cortensor)
- `python -m src.agent "objetivo" --dry-run` simula el SDK completo sin gastar cuota (`--chaos` inyecta fallos)
- `python -m src.agent "objetivo"` corre de verdad; repetir el mismo comando reanuda desde el checkpoint
- Los fallos del SDK se acumulan en `SDK_FEEDBACK.md` (reporte tecnico para los jueces)

## Antes de competir
- `python -m unittest` en verde y un `--dry-run` limpio.
- Un archivo `STOP` en esta carpeta bloquea cualquier envio.
- Alertas y heartbeat: TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID en `.env` (los dos o ninguno).
"""


def check_name(name):
    if not NAME.fullmatch(name) or name in RESERVED:
        raise ValueError(f"invalid track name {name!r}: use 1-40 chars of a-z, 0-9, '-' or '_', "
                         "starting with a letter or digit")


def create(name, dest=None):
    check_name(name)
    dest = Path(dest) if dest else HERE / "tracks"
    target = dest / name
    if target.exists():
        raise FileExistsError(f"{target} already exists; nothing was changed")
    dest.mkdir(parents=True, exist_ok=True)
    staging = dest / f".{name}.partial"  # built aside and renamed, so a failure never leaves half a track
    shutil.rmtree(staging, ignore_errors=True)
    try:
        staging.mkdir()
        for part in COPY:
            source = HERE / part
            if source.is_dir():
                shutil.copytree(source, staging / part, ignore=IGNORE)
            else:
                shutil.copyfile(source, staging / part)
        env = staging / ".env.example"
        env.write_text(f"# Track: {name}\n" + env.read_text("utf-8"), "utf-8")
        (staging / "TRACK.md").write_text(GUIDE.format(name=name), "utf-8")
        for folder in STATE:
            (staging / folder).mkdir()
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(prog="new_track", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="track name, e.g. my-track")
    parser.add_argument("--dest", help="parent folder (default: ./tracks)")
    args = parser.parse_args(argv)
    try:
        target = create(args.name, args.dest)
    except (ValueError, FileExistsError) as err:
        parser.error(str(err))
    print(f"Track ready: {target}\n\n  cd {target}\n  copy .env.example .env      (fill in the real values)\n"
          "  python -m core.runner --dry-run\n\nRead TRACK.md: it lists the 3 files to edit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
