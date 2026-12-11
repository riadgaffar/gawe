"""Build a public research site from selected documents in Git history.

Run from the public repository root. Requires a full checkout, Python 3.12+,
and Git. No Python dependencies, model calls, or GAWE services are needed.
The v1 serialization and SOURCES must remain stable to preserve old hashes.
"""

import hashlib
import html
import json
import os
from pathlib import Path
import subprocess


SOURCES = (
    "README.md",
    "docs/architecture.md",
    "docs/threat-model.md",
    "docs/results.md",
    "docs/roadmap.md",
)


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def main() -> None:
    repository = os.environ.get("GITHUB_REPOSITORY", "riadgaffar/gawe")
    repo_url = f"https://github.com/{repository}"
    if git("rev-parse", "--is-shallow-repository") == "true":
        raise SystemExit("Full Git history is required; use fetch-depth: 0.")

    output = Path("_research_site")
    if output.exists():
        raise SystemExit("_research_site already exists; move or remove it first.")

    commits = git("rev-list", "--first-parent", "HEAD").splitlines()
    latest = commits[0]
    versions = []
    for commit in commits:
        tracked = set(git("ls-tree", "-r", "--name-only", commit).splitlines())
        missing = set(SOURCES) - tracked
        if missing:
            if commit == latest:
                raise SystemExit(f"Missing required documents: {sorted(missing)}")
            continue

        committed_at = git("show", "-s", "--format=%cI", commit)
        source_base = f"{repo_url}/blob/{commit}/"
        sections = [
            "# GAWE research context\n\n"
            f"Repository: {repo_url}\n\n"
            f"Source commit: {commit}\n\n"
            f"Commit timestamp: {committed_at}\n\n"
            "This is a bundle of committed documentation, not a new code audit. "
            "Resolve links inside each document relative to its Source URL.\n"
        ]
        for source in SOURCES:
            contents = subprocess.check_output(
                ["git", "show", f"{commit}:{source}"]
            ).decode("utf-8")
            sections.append(
                f"\n---\n\n# {source}\n\n"
                f"Source: {source_base}{source}\n\n{contents}"
            )

        context = "\n".join(sections).encode("utf-8")
        version_path = f"research/versions/{commit}"
        folder = output / version_path
        folder.mkdir(parents=True)
        (folder / "context.md").write_bytes(context)
        (folder / "index.html").write_text(
            '<!doctype html><meta charset="utf-8">'
            '<title>GAWE research context</title>'
            '<style>body{max-width:90ch;margin:3rem auto;padding:0 1rem;'
            'font:16px/1.5 system-ui}pre{white-space:pre-wrap}</style>'
            f'<pre>{html.escape(context.decode("utf-8"))}</pre>',
            encoding="utf-8",
        )
        manifest = {
            "schema_version": 1,
            "repository": repo_url,
            "source_commit": commit,
            "source_committed_at": committed_at,
            "context_path": f"{version_path}/context.md",
            "context_html_path": f"{version_path}/index.html",
            "sha256": hashlib.sha256(context).hexdigest(),
            "bytes": len(context),
            "sources": [source_base + source for source in SOURCES],
        }
        encoded = json.dumps(manifest, indent=2) + "\n"
        (folder / "manifest.json").write_text(encoded, encoding="utf-8")
        versions.append({"source_commit": commit, "path": version_path})
        if commit == latest:
            (output / "manifest.json").write_text(encoded, encoding="utf-8")
            (output / "index.html").write_text(
                '<!doctype html><meta charset="utf-8">'
                '<title>GAWE research endpoint</title>'
                '<h1>GAWE research endpoint</h1>'
                '<p><a href="manifest.json">Latest manifest</a></p>'
                f'<p><a href="{version_path}/index.html">Read context</a></p>'
                '<p><a href="versions.json">Version index</a></p>',
                encoding="utf-8",
            )

    (output / "versions.json").write_text(
        json.dumps(versions, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Built {len(versions)} snapshots; latest source commit: {latest}")


if __name__ == "__main__":
    main()
