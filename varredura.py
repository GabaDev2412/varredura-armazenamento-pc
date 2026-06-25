#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "rich>=13.7.0",
#   "typer>=0.12.0",
#   "humanize>=4.9.0",
# ]
# ///
"""
🔍 Varredura de Memória — analisa uso de espaço em disco no Mac.

Uso:
    uv run varredura.py                    # varre o home (~)
    uv run varredura.py /                  # varre o disco inteiro
    uv run varredura.py ~/Downloads        # varre um diretório específico
    uv run varredura.py --top 30           # mostra top 30 (padrão: 20)
    uv run varredura.py --depth 4          # profundidade de varredura (padrão: 3)
    uv run varredura.py --min 500MB        # filtra < 500MB (padrão: 10MB)
    uv run varredura.py --no-dedup         # mostra pais e filhos (sem dedup)
    uv run varredura.py --find venv        # busca todos os diretórios 'venv'
    uv run varredura.py --find-dev         # busca venv/.venv/node_modules/...
    uv run varredura.py --exclude ~/Music  # ignora caminhos customizados
    uv run varredura.py --export out.json  # exporta resultado em JSON
    uv run varredura.py --export out.csv   # exporta resultado em CSV
"""

import csv
import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import typer
import humanize
from rich.console import Console
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.panel import Panel
from rich import box

# ──────────────────────────────────────────────────────────────
# Configuração
# ──────────────────────────────────────────────────────────────

app = typer.Typer(
    help="🔍 Varre o Mac e mostra onde está ocupando mais espaço.",
    add_completion=False,
    no_args_is_help=False,
)
console = Console()

# Diretórios que causam dupla contagem ou não devem ser varridos.
# No macOS, /System/Volumes contém firmlinks para /Users, /Applications etc.,
# então varrê-lo junto com / causaria dupla contagem de tudo.
DEFAULT_SKIP_PATHS: frozenset[str] = frozenset({
    "/dev",
    "/proc",
    "/sys",
    "/net",
    "/home",
    "/System/Volumes",        # macOS firmlinks — evita dupla contagem
    "/private/var/vm",        # swap do macOS
    "/private/var/folders",   # cache temporário de apps
    "/.Spotlight-V100",
    "/.fseventsd",
    "/.MobileBackups",
    "/.PKInstallSandboxManager",
})

# Preenchido em runtime com --exclude
_skip_paths: set[str] = set(DEFAULT_SKIP_PATHS)

CATEGORY_ICONS: dict[str, str] = {
    "Applications": "📦",
    "Downloads":    "📥",
    "Documents":    "📄",
    "Desktop":      "🖥️",
    "Movies":       "🎬",
    "Music":        "🎵",
    "Pictures":     "🖼️",
    "Library":      "📚",
    ".Trash":       "🗑️",
    "node_modules": "📦",
    ".cache":       "🗄️",
    "Cache":        "🗄️",
    "Caches":       "🗄️",
    "venv":         "🐍",
    ".venv":        "🐍",
    "site-packages":"🐍",
    "__pycache__":  "🐍",
    ".git":         "🔧",
    "Xcode":        "🛠️",
    "DerivedData":  "🛠️",
    "Simulator":    "📱",
    "iOS DeviceSupport": "📱",
    "Android":      "🤖",
    "Docker":       "🐳",
    "lm_studio":    "🤖",
}

# Categorias de limpeza segura: nome do diretório → comando sugerido
CLEANUP_HINTS: dict[str, str] = {
    ".npm":          "npm cache clean --force",
    "_npx":          "rm -rf ~/.npm/_npx",
    "Caches":        "# apague subdiretórios de apps específicos em ~/Library/Caches",
    "__pycache__":   "find . -type d -name __pycache__ -prune -exec rm -rf {} +",
    "venv":          "rm -rf <caminho>  # recrie com: python -m venv venv",
    ".venv":         "rm -rf <caminho>  # recrie com: python -m venv .venv",
    "node_modules":  "rm -rf <caminho>  # recrie com: npm install",
    ".node_modules": "rm -rf <caminho>  # recrie com: npm install",
    "DerivedData":   "rm -rf ~/Library/Developer/Xcode/DerivedData",
    "Simulator":     "xcrun simctl delete unavailable",
    ".gradle":       "rm -rf ~/.gradle/caches",
    ".cache":        "# verifique o conteúdo antes — pode conter caches de uv, pip, etc.",
}

# ──────────────────────────────────────────────────────────────
# Funções de varredura
# ──────────────────────────────────────────────────────────────

def _should_skip(path: str) -> bool:
    for skip in _skip_paths:
        if path == skip or path.startswith(skip + "/"):
            return True
    return False


def _real_size(stat_result) -> int:
    """
    Retorna o espaço real em disco (como `du`), não o tamanho lógico (como `ls`).
    Usa st_blocks * 512 para contabilizar arquivos esparsos corretamente.
    Exemplo: Docker.raw pode ter st_size=228 GiB mas apenas ~60 GiB alocados.
    """
    blocks = getattr(stat_result, "st_blocks", None)
    if blocks is not None:
        return blocks * 512
    return stat_result.st_size


def _dir_size_recursive(path: str) -> tuple[int, int]:
    """
    Retorna (espaço_real_em_disco_bytes, contagem_arquivos) de forma recursiva.
    - Usa blocos reais (st_blocks) em vez do tamanho lógico (st_size).
    - Respeita _skip_paths para evitar dupla contagem de firmlinks macOS.
    - Não segue symlinks.
    """
    total_size = 0
    total_files = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_file(follow_symlinks=False):
                        total_size += _real_size(entry.stat(follow_symlinks=False))
                        total_files += 1
                    elif entry.is_dir(follow_symlinks=False):
                        if _should_skip(entry.path):
                            continue
                        sub_size, sub_files = _dir_size_recursive(entry.path)
                        total_size += sub_size
                        total_files += sub_files
                except (PermissionError, OSError, FileNotFoundError):
                    pass
    except (PermissionError, OSError, FileNotFoundError):
        pass
    return total_size, total_files


def _list_large_files(path: str, min_bytes: int = 0, top: int = 20) -> list[dict]:
    files = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    real = _real_size(st)
                    apparent = st.st_size
                    files.append({
                        "name":     entry.name,
                        "path":     entry.path,
                        "size":     real,
                        "apparent": apparent,
                        "sparse":   apparent > 0 and real < apparent * 0.9,
                    })
                except (PermissionError, OSError, FileNotFoundError):
                    pass
    except (PermissionError, OSError, FileNotFoundError):
        pass
    files.sort(key=lambda x: x["size"], reverse=True)
    return [f for f in files if f["size"] >= min_bytes][:top]


def find_named_dirs(root: str, names: set[str], progress, task_id) -> list[dict]:
    """
    Varre recursivamente `root` procurando diretórios cujo nome esteja em `names`.
    Não entra dentro dos encontrados para evitar contagem aninhada.
    """
    results: list[dict] = []
    lock = threading.Lock()

    def _walk(path: str) -> None:
        if _should_skip(path):
            return
        try:
            entries = list(os.scandir(path))
        except (PermissionError, OSError):
            return

        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            if _should_skip(entry.path):
                continue

            progress.update(
                task_id,
                description=f"[cyan]Procurando[/] [dim]{_shorten(entry.path, 55)}[/dim]",
            )

            if entry.name in names:
                size, files = _dir_size_recursive(entry.path)
                with lock:
                    results.append({
                        "path":  entry.path,
                        "name":  entry.name,
                        "size":  size,
                        "files": files,
                    })
            else:
                _walk(entry.path)

    _walk(root)
    return results


def scan_path(root: str, depth: int, progress, task_id) -> list[dict]:
    """
    Varre `root` até `depth` níveis.
    Paralela nos dois primeiros níveis para máxima velocidade.
    """
    results: list[dict] = []
    lock = threading.Lock()

    def _record(entry_path: str, entry_name: str, current_depth: int) -> None:
        size, files = _dir_size_recursive(entry_path)
        with lock:
            results.append({
                "path":  entry_path,
                "name":  entry_name,
                "size":  size,
                "files": files,
                "depth": current_depth,
            })

    def _collect_dirs(path: str, current_depth: int) -> list:
        """Coleta subdiretórios sem medir tamanho (rápido)."""
        if current_depth > depth or _should_skip(path):
            return []
        try:
            entries = list(os.scandir(path))
        except (PermissionError, OSError):
            return []
        return [
            e for e in entries
            if not e.is_symlink()
            and e.is_dir(follow_symlinks=False)
            and not _should_skip(e.path)
        ]

    def _scan(path: str, current_depth: int) -> None:
        subdirs = _collect_dirs(path, current_depth)

        # Paralela nos dois primeiros níveis para velocidade
        if current_depth <= 1 and len(subdirs) > 1:
            futures = []
            with ThreadPoolExecutor(max_workers=min(12, len(subdirs))) as pool:
                for entry in subdirs:
                    progress.update(
                        task_id,
                        description=f"[cyan]Varrendo[/] [dim]{_shorten(entry.path, 55)}[/dim]",
                    )
                    futures.append(pool.submit(_record, entry.path, entry.name, current_depth + 1))
                    futures.append(pool.submit(_scan, entry.path, current_depth + 1))
                for f in as_completed(futures):
                    f.result()
        else:
            for entry in subdirs:
                progress.update(
                    task_id,
                    description=f"[cyan]Varrendo[/] [dim]{_shorten(entry.path, 55)}[/dim]",
                )
                _record(entry.path, entry.name, current_depth + 1)
                _scan(entry.path, current_depth + 1)

    _scan(root, 0)
    return results


def _remove_ancestor_overlap(results: list[dict]) -> list[dict]:
    """Remove diretórios ancestrais quando seus filhos já estão na lista."""
    all_paths = {r["path"] for r in results}
    return [
        r for r in results
        if not any(
            p != r["path"] and p.startswith(r["path"] + "/")
            for p in all_paths
        )
    ]


# ──────────────────────────────────────────────────────────────
# Exportação
# ──────────────────────────────────────────────────────────────

def _export(results: list[dict], path: str) -> None:
    out = Path(path)
    if out.suffix.lower() == ".csv":
        with open(out, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["path", "name", "size_bytes", "size_human", "files"])
            writer.writeheader()
            for r in results:
                writer.writerow({
                    "path":       r["path"],
                    "name":       r["name"],
                    "size_bytes": r["size"],
                    "size_human": humanize.naturalsize(r["size"], binary=True),
                    "files":      r.get("files", 0),
                })
    else:
        payload = [
            {
                "path":       r["path"],
                "name":       r["name"],
                "size_bytes": r["size"],
                "size_human": humanize.naturalsize(r["size"], binary=True),
                "files":      r.get("files", 0),
            }
            for r in results
        ]
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    console.print(f"[dim]💾  Exportado para[/dim] [cyan]{out.resolve()}[/cyan]\n")


# ──────────────────────────────────────────────────────────────
# Sugestões de limpeza inteligentes
# ──────────────────────────────────────────────────────────────

def _print_cleanup_hints(results: list[dict]) -> None:
    found_hints: list[tuple[str, str, int]] = []  # (nome, comando, tamanho)
    for r in results:
        hint = CLEANUP_HINTS.get(r["name"])
        if hint:
            cmd = hint.replace("<caminho>", r["path"])
            found_hints.append((r["name"], cmd, r["size"]))

    if not found_hints:
        return

    lines = []
    for name, cmd, size in found_hints:
        sz = humanize.naturalsize(size, binary=True)
        lines.append(
            f"  {_icon(name)} [bold]{name}[/bold] [dim]({sz})[/dim]\n"
            f"     [red]{cmd}[/red]"
        )

    console.print(Panel(
        "\n\n".join(lines),
        title="[bold]🧹  Sugestões de limpeza",
        border_style="yellow",
        padding=(0, 2),
    ))
    console.print()


# ──────────────────────────────────────────────────────────────
# Helpers visuais
# ──────────────────────────────────────────────────────────────

def _shorten(path: str, max_len: int) -> str:
    home = str(Path.home())
    if path.startswith(home):
        path = "~" + path[len(home):]
    if len(path) > max_len:
        path = "…" + path[-(max_len - 1):]
    return path


def _parse_size(s: str) -> int:
    s = s.strip().upper()
    for suffix, mult in [("GB", 1024**3), ("MB", 1024**2), ("KB", 1024), ("B", 1)]:
        if s.endswith(suffix):
            try:
                return int(float(s[: -len(suffix)]) * mult)
            except ValueError:
                pass
    try:
        return int(s)
    except ValueError:
        return 0


def _bar(ratio: float, width: int = 28) -> str:
    filled = max(0, min(width, round(ratio * width)))
    return "█" * filled + "░" * (width - filled)


def _bar_color(ratio: float) -> str:
    if ratio > 0.75:
        return "bold red"
    if ratio > 0.45:
        return "yellow"
    return "green"


def _icon(name: str) -> str:
    return CATEGORY_ICONS.get(name, "📁")


def _size_color(size: int) -> str:
    if size > 10 * 1024**3:
        return "bold red"
    if size > 1 * 1024**3:
        return "yellow"
    if size > 100 * 1024**2:
        return "white"
    return "dim white"


# ──────────────────────────────────────────────────────────────
# Comando principal
# ──────────────────────────────────────────────────────────────

@app.command()
def main(
    path: Optional[str] = typer.Argument(None, help="Caminho para varrer (padrão: ~)"),
    top: int            = typer.Option(20,      "--top",        "-n", help="Quantidade de diretórios a exibir"),
    depth: int          = typer.Option(3,       "--depth",      "-d", help="Profundidade da varredura"),
    min_size: str       = typer.Option("10MB",  "--min",        "-m", help="Tamanho mínimo (ex: 100MB, 1GB)"),
    sort_files: bool    = typer.Option(False,   "--sort-files", "-f", help="Ordena por nº de arquivos"),
    no_dedup: bool      = typer.Option(False,   "--no-dedup",         help="Mostra pais e filhos sem deduplicar"),
    find: Optional[str] = typer.Option(None,    "--find",       "-F", help="Busca diretórios por nome (vírgula p/ múltiplos)"),
    find_dev: bool      = typer.Option(False,   "--find-dev",         help="Atalho: busca venv, .venv, node_modules, .node_modules"),
    exclude: Optional[list[str]] = typer.Option(None, "--exclude", "-e", help="Caminhos a ignorar (pode repetir)"),
    export: Optional[str]        = typer.Option(None, "--export",       help="Exporta resultado para .json ou .csv"),
) -> None:
    """🔍 Varre o Mac e mostra onde está ocupando mais espaço."""

    # Registra exclusões customizadas globalmente
    if exclude:
        for ex in exclude:
            _skip_paths.add(os.path.expanduser(ex.rstrip("/")))

    scan_root = os.path.expanduser(path or "~")
    if not os.path.isdir(scan_root):
        console.print(f"\n[red]❌  Caminho não encontrado:[/red] {scan_root}\n")
        raise typer.Exit(1)

    min_bytes = _parse_size(min_size)

    # ── Modo --find ──────────────────────────────────────────────
    DEV_NAMES: set[str] = {"venv", ".venv", "node_modules", ".node_modules"}

    if find_dev or find:
        names: set[str] = DEV_NAMES.copy() if find_dev else set()
        if find:
            names.update(n.strip() for n in find.split(",") if n.strip())

        console.print()
        console.print(Panel.fit(
            f"[bold cyan]🔎  Busca de Diretórios por Nome[/bold cyan]\n"
            f"[dim]Raiz:[/dim] [white]{scan_root}[/white]   "
            f"[dim]Procurando:[/dim] [white]{', '.join(sorted(names))}[/white]",
            border_style="bright_blue",
            padding=(0, 2),
        ))
        console.print()

        with Progress(
            SpinnerColumn(spinner_name="dots"),
            TextColumn("[progress.description]{task.description}"),
            TimeElapsedColumn(),
            console=console,
            transient=True,
        ) as progress:
            task_id = progress.add_task("[cyan]Iniciando busca...", total=None)
            found = find_named_dirs(scan_root, names, progress, task_id)

        if not found:
            console.print(f"[yellow]⚠️  Nenhum diretório encontrado com os nomes: {', '.join(sorted(names))}[/yellow]\n")
            raise typer.Exit(0)

        found = [f for f in found if f["size"] >= min_bytes]
        found.sort(key=lambda x: x["size"], reverse=True)
        found = found[:top]

        total_size = sum(f["size"] for f in found)
        max_sz     = found[0]["size"] or 1

        by_name: dict[str, list] = {}
        for f in found:
            by_name.setdefault(f["name"], []).append(f)

        ftable = Table(
            title=f"  🔎  {len(found)} diretório(s) encontrado(s)",
            title_style="bold",
            box=box.ROUNDED,
            border_style="bright_blue",
            header_style="bold cyan",
            show_lines=True,
            padding=(0, 1),
            min_width=90,
        )
        ftable.add_column("#",         style="dim", width=3,          justify="right")
        ftable.add_column("",          width=2,                       justify="center")
        ftable.add_column("Caminho",   min_width=32, max_width=52,    no_wrap=True)
        ftable.add_column("Tamanho",   width=10,                      justify="right")
        ftable.add_column("Arquivos",  width=9,                       justify="right")
        ftable.add_column("Proporção", min_width=32)

        for rank, item in enumerate(found, 1):
            ratio    = item["size"] / max_sz
            color    = _bar_color(ratio)
            bar      = f"[{color}]{_bar(ratio, 24)}[/{color}] [dim]{ratio:.0%}[/dim]"
            sz_color = _size_color(item["size"])

            ftable.add_row(
                str(rank),
                _icon(item["name"]),
                f"[white]{_shorten(item['path'], 50)}[/white]",
                f"[{sz_color}]{humanize.naturalsize(item['size'], binary=True)}[/{sz_color}]",
                f"[dim]{item['files']:,}[/dim]",
                bar,
            )

        console.print(ftable)
        console.print()

        summary_lines = []
        for name in sorted(by_name):
            group      = by_name[name]
            group_size = sum(g["size"] for g in group)
            summary_lines.append(
                f"  {_icon(name)} [bold]{name}[/bold]  "
                f"[dim]{len(group)} instância(s)[/dim]  "
                f"[yellow]{humanize.naturalsize(group_size, binary=True)}[/yellow]"
            )
        summary_lines.append(
            f"\n  [dim]Total geral:[/dim]  "
            f"[bold]{humanize.naturalsize(total_size, binary=True)}[/bold]"
        )

        console.print(Panel(
            "\n".join(summary_lines),
            title="[bold]Resumo por tipo",
            border_style="dim",
            padding=(0, 2),
        ))
        console.print()

        _print_cleanup_hints(found)

        if export:
            _export(found, export)

        raise typer.Exit(0)

    # ── Cabeçalho ───────────────────────────────────────────────
    console.print()
    excluded_note = f"   [dim]Excluindo:[/dim] [white]{', '.join(exclude)}[/white]" if exclude else ""
    console.print(Panel.fit(
        f"[bold cyan]🔍  Varredura de Espaço em Disco[/bold cyan]\n"
        f"[dim]Caminho:[/dim] [white]{scan_root}[/white]   "
        f"[dim]Profundidade:[/dim] [white]{depth}[/white]   "
        f"[dim]Top:[/dim] [white]{top}[/white]{excluded_note}",
        border_style="bright_blue",
        padding=(0, 2),
    ))
    console.print()

    # ── Info do disco ────────────────────────────────────────────
    disk = None
    try:
        disk = shutil.disk_usage(scan_root)
        used_ratio = disk.used / disk.total
        bar_color  = "red" if used_ratio > 0.9 else "yellow" if used_ratio > 0.7 else "green"

        console.print(Panel(
            f"  [{bar_color}]{_bar(used_ratio, 40)}[/{bar_color}]  [bold]{used_ratio:.1%}[/bold] usado\n\n"
            f"  [dim]Total :[/dim]  [bold]{humanize.naturalsize(disk.total, binary=True):>10}[/bold]\n"
            f"  [dim]Usado :[/dim]  [bold {bar_color}]{humanize.naturalsize(disk.used, binary=True):>10}[/bold {bar_color}]\n"
            f"  [dim]Livre :[/dim]  [bold green]{humanize.naturalsize(disk.free, binary=True):>10}[/bold green]",
            title="[bold]💾  Disco",
            border_style=bar_color,
            padding=(0, 2),
        ))
    except OSError:
        console.print("[dim]Não foi possível obter info do disco.[/dim]")

    console.print()

    # ── Varredura ────────────────────────────────────────────────
    with Progress(
        SpinnerColumn(spinner_name="dots"),
        TextColumn("[progress.description]{task.description}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        task_id = progress.add_task("[cyan]Iniciando varredura...", total=None)
        results = scan_path(scan_root, depth=depth, progress=progress, task_id=task_id)

    if not results:
        large_files = _list_large_files(scan_root, min_bytes=min_bytes, top=top)
        if not large_files:
            console.print("[yellow]⚠️  Nenhum subdiretório ou arquivo encontrado.[/yellow]\n")
            raise typer.Exit(0)

        ftable = Table(
            title="  📄  Arquivos neste diretório",
            title_style="bold",
            box=box.ROUNDED,
            border_style="bright_blue",
            header_style="bold cyan",
            show_lines=True,
            padding=(0, 1),
            min_width=90,
        )
        ftable.add_column("#",                 style="dim", width=3,   justify="right")
        ftable.add_column("Arquivo",           min_width=32, max_width=52, no_wrap=True)
        ftable.add_column("Disco real",        width=12,                justify="right")
        ftable.add_column("Tamanho lógico",    width=14,                justify="right")
        ftable.add_column("Proporção relativa",min_width=32)

        max_sz = large_files[0]["size"] or 1
        for rank, f in enumerate(large_files, 1):
            ratio    = f["size"] / max_sz
            color    = _bar_color(ratio)
            bar      = f"[{color}]{_bar(ratio, 24)}[/{color}] [dim]{ratio:.0%}[/dim]"
            sz_color = _size_color(f["size"])
            sparse_tag = " [dim](esparso)[/dim]" if f["sparse"] else ""

            ftable.add_row(
                str(rank),
                f"[white]{f['name']}[/white]{sparse_tag}",
                f"[{sz_color}]{humanize.naturalsize(f['size'], binary=True)}[/{sz_color}]",
                f"[dim]{humanize.naturalsize(f['apparent'], binary=True)}[/dim]",
                bar,
            )

        console.print(ftable)
        console.print()
        console.print(Panel(
            "[dim]Disco real[/dim] = blocos alocados (como [cyan]du[/cyan])   "
            "[dim]Tamanho lógico[/dim] = tamanho aparente (como [cyan]ls -l[/cyan])\n"
            "[dim]Arquivos[/dim] [bold](esparso)[/bold][dim] têm tamanho lógico muito maior que o espaço real ocupado.[/dim]",
            border_style="dim", padding=(0, 2),
        ))
        console.print()

        if export:
            _export(large_files, export)

        raise typer.Exit(0)

    # ── Filtro, dedup e ordenação ────────────────────────────────
    results = [r for r in results if r["size"] >= min_bytes]
    sort_key = "files" if sort_files else "size"
    results.sort(key=lambda x: x[sort_key], reverse=True)

    if not no_dedup:
        results = _remove_ancestor_overlap(results)

    results_top = results[:top]

    if not results_top:
        console.print(f"[yellow]⚠️  Nenhum diretório maior que {min_size} encontrado.[/yellow]\n")
        raise typer.Exit(0)

    max_val = results_top[0][sort_key]

    # ── Tabela ───────────────────────────────────────────────────
    sort_label = "Arquivos" if sort_files else "Tamanho"
    dedup_note = "" if no_dedup else " [dim](diretórios únicos — sem sobreposição pai/filho)[/dim]"
    table = Table(
        title=f"  🗂️   Top {len(results_top)} Diretórios por {sort_label}{dedup_note}",
        title_style="bold",
        box=box.ROUNDED,
        border_style="bright_blue",
        header_style="bold cyan",
        show_lines=True,
        padding=(0, 1),
        min_width=90,
    )
    table.add_column("#",                  style="dim", width=3,              justify="right")
    table.add_column("",                   width=2,                           justify="center")
    table.add_column("Diretório",          min_width=28, max_width=48,        no_wrap=True)
    table.add_column("Tamanho",            width=10,                          justify="right")
    table.add_column("Arquivos",           width=9,                           justify="right")
    table.add_column("Proporção relativa", min_width=36)

    for rank, item in enumerate(results_top, 1):
        val      = item[sort_key]
        ratio    = val / max_val if max_val else 0
        color    = _bar_color(ratio)
        bar      = f"[{color}]{_bar(ratio, 26)}[/{color}] [dim]{ratio:.0%}[/dim]"
        sz_color = _size_color(item["size"])

        table.add_row(
            str(rank),
            _icon(item["name"]),
            f"[white]{_shorten(item['path'], 46)}[/white]",
            f"[{sz_color}]{humanize.naturalsize(item['size'], binary=True)}[/{sz_color}]",
            f"[dim]{item['files']:,}[/dim]",
            bar,
        )

    console.print(table)
    console.print()

    # ── Rodapé ───────────────────────────────────────────────────
    total_shown = sum(r["size"] for r in results_top)
    total_dirs  = len(results)

    footer_parts = [
        f"[dim]Diretórios únicos encontrados:[/dim] [bold]{total_dirs:,}[/bold]",
        f"[dim]Soma do top {len(results_top)}:[/dim] [bold]{humanize.naturalsize(total_shown, binary=True)}[/bold]",
    ]
    if disk:
        footer_parts.append(f"[dim]({total_shown / disk.used:.1%} do espaço usado)[/dim]")

    console.print(Panel("   ".join(footer_parts), border_style="dim", padding=(0, 2)))
    console.print()

    tip_path = results_top[0]["path"]
    console.print(
        "[dim]💡  Dica: aponte para um subdiretório para detalhar mais, ex:[/dim]\n"
        f"   [cyan]uv run varredura.py '{tip_path}' --depth 3[/cyan]\n"
    )

    _print_cleanup_hints(results_top)

    if export:
        _export(results_top, export)


if __name__ == "__main__":
    app()
