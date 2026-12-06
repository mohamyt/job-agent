"""Create a locally tailored CV by reordering intact LaTeX sections."""
import re
import shutil
import subprocess
from pathlib import Path


def tailor_cv(cv_tex_path: Path, job_title: str, job_description: str, output_dir: Path) -> Path:
    """Keep every CV fact intact and move the most relevant sections first."""
    source = Path(cv_tex_path).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"CV source not found: {source}")
    tex = source.read_text(encoding="utf-8")
    headings = list(re.finditer(r"(?m)^\s*\\section\*?\{([^}]+)\}", tex))
    if not headings:
        raise ValueError("CV source has no section headings to tailor.")

    job_terms = {
        token.casefold()
        for token in re.findall(r"[A-Za-z][A-Za-z0-9+#.-]{2,}", f"{job_title} {job_description}")
    }
    stop = {"the", "and", "for", "with", "from", "this", "that", "you", "your", "job", "role"}
    job_terms -= stop
    prefix = tex[:headings[0].start()]
    sections = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(tex)
        block = tex[heading.start():end]
        body_terms = {
            token.casefold()
            for token in re.findall(r"[A-Za-z][A-Za-z0-9+#.-]{2,}", block)
        } - stop
        heading_name = heading.group(1).strip()
        sections.append((len(job_terms & body_terms), index, heading_name, block))
    sections.sort(key=lambda item: (-item[0], item[1]))

    destination = Path(output_dir).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", job_title).strip("_")[:48] or "job"
    tex_path = destination / f"CV_{slug}.tex"
    pdf_path = destination / f"CV_{slug}.pdf"
    tailored = prefix + "\n".join(section[3] for section in sections)
    tex_path.write_text(tailored, encoding="utf-8")

    # Copy local assets referenced by the source, preserving relative paths.
    for match in re.finditer(r"\\includegraphics(?:\[[^]]*\])?\{([^}]+)\}", tex):
        asset_name = match.group(1).strip()
        asset_path = (source.parent / asset_name).resolve()
        if asset_path.is_file():
            relative = asset_path.relative_to(source.parent)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(asset_path, target)

    latexmk = shutil.which("latexmk")
    if not latexmk:
        raise RuntimeError("latexmk is required to build the locally tailored CV.")
    result = subprocess.run(
        [latexmk, "-pdf", "-interaction=nonstopmode", "-halt-on-error", tex_path.name],
        cwd=destination,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode != 0 or not pdf_path.is_file():
        detail = (result.stdout + "\n" + result.stderr)[-4000:]
        raise RuntimeError(f"Tailored CV did not compile successfully: {detail}")
    return pdf_path
