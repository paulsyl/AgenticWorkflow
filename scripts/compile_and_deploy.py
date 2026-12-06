#!/usr/bin/env python3
"""
compile_and_deploy.py

Single Source of Truth compiler and cross-platform deployer for Agentic Workflow.
Reads master agent definitions from `agents/*.md` and automatically:
1. Validates templates (rejects dotfiles, empty files, and missing frontmatter)
2. Compiles Antigravity Skills into `skills/<name>/SKILL.md`
3. Compiles GitHub Copilot Agents into `.github/agents/<name>.agent.md`
4. Cross-platform deploys to macOS, Linux/WSL, and Windows Native target profiles
   with manifest-based stale-artifact pruning.
"""

import argparse
import json
import os
import platform
import re
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO_ROOT / "agents"
SKILLS_DIR = REPO_ROOT / "skills"
COPILOT_AGENTS_DIR = REPO_ROOT / ".github" / "agents"
MANIFEST_PATH = Path.home() / ".agw-deploy-manifest.json"
VALID_STEM_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Model slug mapping for Copilot CLI format
MODEL_SLUGS = {
    "Claude Sonnet 5.5 (copilot)": "claude-sonnet-5.5",
    "Claude Opus 5.5 (copilot)": "claude-opus-5.5",
    "Gemini 4 Carbon (copilot)": "gemini-4-carbon",
    "Gemini 4 Neon (copilot)": "gemini-4-neon",
    "Gemini 4 Hydrogen (copilot)": "gemini-4-hydrogen",
    "GPT-6.1 Sol (copilot)": "gpt-6.1-sol",
    "GPT-6 Luna (copilot)": "gpt-6-luna",
    "GPT-5.3-Codex (copilot)": "gpt-5.3-codex",
    "MAI Code 2 (copilot)": "mai-code-2",
    "MAI Code 2 Flash (copilot)": "mai-code-2-flash",
}


def get_target_paths():
    """Resolves deployment paths across macOS, Linux/WSL, and Windows Native."""
    system = platform.system().lower()
    home = Path.home()

    paths = {
        "antigravity": [],
        "copilot_prompts": [],
        "copilot_cli": [],
        "vscode_settings": None,
    }

    if system == "darwin":  # macOS
        vscode_dir = home / "Library" / "Application Support" / "Code" / "User"
        paths["antigravity"].append(home / ".gemini" / "config" / "skills")
        paths["copilot_prompts"].append(vscode_dir / "prompts" / "agents")
        paths["copilot_prompts"].append(vscode_dir / "profiles" / "builtin" / "agents")
        paths["copilot_cli"].append(home / ".copilot" / "agents")
        paths["vscode_settings"] = vscode_dir / "settings.json"

    elif system == "windows":  # Windows Native
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        vscode_dir = appdata / "Code" / "User"
        paths["antigravity"].append(home / ".gemini" / "config" / "skills")
        paths["copilot_prompts"].append(vscode_dir / "prompts" / "agents")
        paths["copilot_prompts"].append(vscode_dir / "profiles" / "builtin" / "agents")
        paths["copilot_cli"].append(home / ".copilot" / "agents")
        paths["vscode_settings"] = vscode_dir / "settings.json"

    else:  # Linux / WSL Ubuntu
        vscode_dir = home / ".config" / "Code" / "User"
        paths["antigravity"].append(home / ".gemini" / "config" / "skills")
        paths["copilot_prompts"].append(vscode_dir / "prompts" / "agents")
        paths["copilot_cli"].append(home / ".copilot" / "agents")
        paths["vscode_settings"] = vscode_dir / "settings.json"

        # WSL Special Case: Check if Windows user directory is mounted under /mnt/c/Users
        wsl_c_users = Path("/mnt/c/Users")
        if wsl_c_users.exists():
            for win_user in wsl_c_users.iterdir():
                if win_user.is_dir() and win_user.name not in [
                    "Public",
                    "Default",
                    "Default User",
                    "desktop.ini",
                ]:
                    win_gemini = win_user / ".gemini" / "config" / "skills"
                    if win_gemini.parent.exists():
                        paths["antigravity"].append(win_gemini)

                    win_vscode = win_user / "AppData" / "Roaming" / "Code" / "User"
                    if win_vscode.exists():
                        paths["copilot_prompts"].append(win_vscode / "prompts" / "agents")
                        paths["copilot_prompts"].append(
                            win_vscode / "profiles" / "builtin" / "agents"
                        )

    return paths


def parse_master_template(template_path: Path):
    """Parses a master markdown template in agents/*.md."""
    text = template_path.read_text(encoding="utf-8")
    frontmatter = {}
    content = text

    match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if match:
        fm_text, content = match.groups()
        for line in fm_text.splitlines():
            if ":" in line:
                key, val = line.split(":", 1)
                key = key.strip()
                val = val.strip()
                if val.startswith("[") and val.endswith("]"):
                    items = [i.strip().strip("'\"") for i in val[1:-1].split(",")]
                    frontmatter[key] = items
                else:
                    frontmatter[key] = val.strip("'\"")

    return frontmatter, content, text


def validate_master_template(template_path: Path):
    """Validates a master agent template; returns (is_valid, reason)."""
    name = template_path.name
    stem = template_path.stem

    if name.startswith(".") or not VALID_STEM_RE.match(stem):
        return False, f"invalid filename/stem '{name}' (must match ^[a-z0-9][a-z0-9-]*\\.md$)"

    text = template_path.read_text(encoding="utf-8")
    if not text.strip():
        return False, "file is empty"

    frontmatter, body, _ = parse_master_template(template_path)
    if not frontmatter:
        return False, "missing YAML frontmatter block"
    if not frontmatter.get("name"):
        return False, "missing required frontmatter field 'name'"
    if not frontmatter.get("description"):
        return False, "missing required frontmatter field 'description'"
    if not body.strip():
        return False, "missing markdown body after frontmatter"

    return True, ""


COPILOT_TOKENS = {
    "{{CONFIG_PATH}}": ".github/workflow-config.md",
    "{{SETUP_CMD}}": "@setup-workflow",
    "{{IGNORE_FILE}}": ".copilotignore",
    "{{INSTRUCTIONS_FILE}}": ".github/copilot-instructions.md",
}

ANTIGRAVITY_TOKENS = {
    "{{CONFIG_PATH}}": ".agents/core-workflow-config.md",
    "{{SETUP_CMD}}": "/setup-workflow",
    "{{IGNORE_FILE}}": ".antigravityignore",
    "{{INSTRUCTIONS_FILE}}": "GEMINI.md",
}


def parse_args():
    """Parses deployment flags.

    Profiles:
    - copilot (default): emit Copilot-only instruction artifacts
    - antigravity: emit Antigravity-only instruction artifacts
    - all: emit both sets (for mixed environments)
    """
    parser = argparse.ArgumentParser(description="Compile and deploy workflow agents.")
    parser.add_argument(
        "--profile",
        choices=["copilot", "antigravity", "all"],
        default=os.environ.get("AGW_DEPLOY_PROFILE", "copilot"),
        help="Deployment profile. Defaults to 'copilot'.",
    )
    return parser.parse_args()


def compile_for_target(text: str, token_map: dict, agent_prefix: str) -> str:
    """Universal compiler: replace tokens + agent cross-references."""
    for placeholder, value in token_map.items():
        text = text.replace(placeholder, value)
    # {{@agent-name}} → @agent-name (Copilot) or /agent-name (Antigravity)
    text = re.sub(r"\{\{@([\w-]+)\}\}", lambda m: agent_prefix + m.group(1), text)
    return text


def compile_antigravity_skill(stem: str, text: str) -> str:
    """Transforms template into Antigravity SKILL.md format."""
    text = compile_for_target(text, ANTIGRAVITY_TOKENS, agent_prefix="/")

    # Extract optional antigravity-model guidance before stripping non-SKILL frontmatter
    ag_model_match = re.search(
        r"^antigravity-model:\s*(.+)$", text, flags=re.MULTILINE
    )
    ag_model = ag_model_match.group(1).strip().strip("'\"") if ag_model_match else None

    # Strip Copilot-only & custom model frontmatter (Antigravity SKILL.md uses name + description)
    text = re.sub(r"^model:\s*\[.*?\]\n?", "", text, flags=re.MULTILINE)
    text = re.sub(r"^models:\s*\n(\s+.*\n)*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^antigravity-model:\s*.*\n?", "", text, flags=re.MULTILINE)

    # Surface the recommended Antigravity model right beneath the H1 heading
    if ag_model and "**Recommended Antigravity Model:**" not in text:
        text = re.sub(
            r"(^# .+$)",
            rf"\1\n\n> **Recommended Antigravity Model:** {ag_model}",
            text,
            count=1,
            flags=re.MULTILINE,
        )

    return text


def compile_copilot_agent(stem: str, text: str) -> str:
    """Transforms template into GitHub Copilot .agent.md format."""
    text = compile_for_target(text, COPILOT_TOKENS, agent_prefix="@")
    # Strip Antigravity-only frontmatter so Copilot agent schema stays clean
    text = re.sub(r"^antigravity-model:\s*.*\n?", "", text, flags=re.MULTILINE)
    return text


def convert_model_for_cli(text: str) -> str:
    """Converts array model frontmatter to scalar model slug for Copilot CLI compatibility."""

    def cli_model(match):
        models = [item.strip().strip("'\"") for item in match.group(1).split(",")]
        for m in models:
            if m in MODEL_SLUGS:
                return f"model: {MODEL_SLUGS[m]}"
        fallback = re.sub(r"\s*\(copilot\)\s*$", "", models[0], flags=re.IGNORECASE)
        fallback = re.sub(r"\s+", "-", fallback.strip().lower())
        return f"model: {fallback}"

    return re.sub(r"^model:\s*\[([^\n]+)\]$", cli_model, text, flags=re.MULTILINE)


def load_manifest() -> dict:
    """Loads previously deployed item manifest for safe stale-artifact pruning."""
    if MANIFEST_PATH.exists():
        try:
            data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_manifest(manifest: dict):
    """Persists deployed item manifest outside target skill/agent directories."""
    try:
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def prune_invalid_skill_dirs(ag_base: Path) -> list:
    """Removes malformed skill directories (dotfiles, whitespace names, or 0-byte SKILL.md)."""
    removed = []
    if not ag_base.exists():
        return removed
    for entry in ag_base.iterdir():
        if not entry.is_dir():
            continue
        name = entry.name
        skill_md = entry / "SKILL.md"
        is_malformed_name = name.startswith(".") or not name.strip()
        is_empty_skill = skill_md.exists() and skill_md.stat().st_size == 0
        if is_malformed_name or is_empty_skill:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(name)
    return removed


def build_and_deploy(args):
    if not AGENTS_DIR.exists():
        print(f"Error: {AGENTS_DIR} directory does not exist.")
        sys.exit(1)

    candidate_files = sorted(AGENTS_DIR.glob("*.md"))
    if not candidate_files:
        print(f"Error: No master template files found in {AGENTS_DIR}.")
        sys.exit(1)

    master_files = []
    for candidate in candidate_files:
        is_valid, reason = validate_master_template(candidate)
        if not is_valid:
            print(f"  ⚠ Skipping invalid template '{candidate.name}': {reason}")
            continue
        master_files.append(candidate)

    if not master_files:
        print(f"Error: No valid master template files found in {AGENTS_DIR}.")
        sys.exit(1)

    print(f"Found {len(master_files)} valid master agent templates in agents/")
    print("Compiling targets...")

    # Clean local build directories before compiling so deleted templates cannot linger
    if SKILLS_DIR.exists():
        for existing in SKILLS_DIR.iterdir():
            if existing.is_dir():
                shutil.rmtree(existing)
            else:
                existing.unlink()
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    if COPILOT_AGENTS_DIR.exists():
        for existing in COPILOT_AGENTS_DIR.glob("*.agent.md"):
            existing.unlink()
    COPILOT_AGENTS_DIR.mkdir(parents=True, exist_ok=True)

    antigravity_count = 0
    copilot_count = 0
    compiled_skill_names = []
    compiled_agent_files = []

    for master_file in master_files:
        stem = master_file.stem
        raw_text = master_file.read_text(encoding="utf-8")

        # 1. Compile Antigravity Skill
        skill_text = compile_antigravity_skill(stem, raw_text)
        skill_sub_dir = SKILLS_DIR / stem
        skill_sub_dir.mkdir(parents=True, exist_ok=True)
        (skill_sub_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")
        compiled_skill_names.append(stem)
        antigravity_count += 1

        # 2. Compile Copilot Agent
        agent_text = compile_copilot_agent(stem, raw_text)
        agent_filename = f"{stem}.agent.md"
        agent_file = COPILOT_AGENTS_DIR / agent_filename
        agent_file.write_text(agent_text, encoding="utf-8")
        compiled_agent_files.append(agent_filename)
        copilot_count += 1

    print(f"  ✓ Compiled {antigravity_count} Antigravity Skills -> skills/<name>/SKILL.md")
    print(f"  ✓ Compiled {copilot_count} Copilot Agents -> .github/agents/<name>.agent.md")

    # 3. Compile Project Instructions (INSTRUCTIONS.md -> target instruction files)
    instructions_file = REPO_ROOT / "INSTRUCTIONS.md"
    if instructions_file.exists():
        instructions_text = instructions_file.read_text(encoding="utf-8")

        instruction_targets = {}
        if args.profile in ["copilot", "all"]:
            instruction_targets[".github/copilot-instructions.md"] = instructions_text
        if args.profile in ["antigravity", "all"]:
            instruction_targets["GEMINI.md"] = instructions_text
        if args.profile == "all":
            instruction_targets.update(
                {
                    "CLAUDE.md": instructions_text,
                    ".cursorrules": instructions_text,
                }
            )

        for rel_path, content in instruction_targets.items():
            target_path = REPO_ROOT / rel_path
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(content, encoding="utf-8")

        if args.profile == "all":
            print(
                "  ✓ Compiled Project Instructions -> GEMINI.md, .github/copilot-instructions.md, CLAUDE.md, .cursorrules"
            )
        elif args.profile == "copilot":
            stale_gemini = REPO_ROOT / "GEMINI.md"
            if stale_gemini.exists():
                try:
                    if stale_gemini.read_text(encoding="utf-8") == instructions_text:
                        stale_gemini.unlink()
                        print("  ✓ Removed stale generated GEMINI.md (Copilot profile)")
                except Exception:
                    pass
            print("  ✓ Compiled Project Instructions -> .github/copilot-instructions.md")
        else:
            stale_copilot = REPO_ROOT / ".github" / "copilot-instructions.md"
            if stale_copilot.exists():
                try:
                    if stale_copilot.read_text(encoding="utf-8") == instructions_text:
                        stale_copilot.unlink()
                        print(
                            "  ✓ Removed stale generated .github/copilot-instructions.md (Antigravity profile)"
                        )
                except Exception:
                    pass
            print("  ✓ Compiled Project Instructions -> GEMINI.md")

    # 4. Deploy to System Target Paths with stale-artifact pruning
    target_paths = get_target_paths()
    manifest = load_manifest()
    print("\nDeploying to environment target profiles...")

    # Deploy Antigravity Skills
    deployed_ag = set()
    current_skills_set = set(compiled_skill_names)
    for ag_base in target_paths["antigravity"]:
        try:
            ag_base.mkdir(parents=True, exist_ok=True)
            key = f"antigravity:{ag_base}"
            prev_managed = set(manifest.get(key, []))

            # Prune previously managed skills that were removed from agents/
            for stale_skill in sorted(prev_managed - current_skills_set):
                stale_path = ag_base / stale_skill
                if stale_path.exists() and stale_path.is_dir():
                    shutil.rmtree(stale_path, ignore_errors=True)
                    print(f"  🧹 Pruned stale Antigravity skill: {stale_path}")

            # Defensive cleanup for any malformed/0-byte skill dirs
            for bad_name in prune_invalid_skill_dirs(ag_base):
                print(f"  🧹 Removed malformed skill dir: {ag_base / bad_name}")

            for skill_name in compiled_skill_names:
                skill_dir = SKILLS_DIR / skill_name
                dest = ag_base / skill_name
                dest.mkdir(parents=True, exist_ok=True)
                for item in skill_dir.iterdir():
                    if item.is_file():
                        shutil.copy2(item, dest / item.name)

            manifest[key] = sorted(current_skills_set)
            deployed_ag.add(str(ag_base))
        except Exception:
            pass

    for d in sorted(deployed_ag):
        print(f"  ✓ [Antigravity Skills] -> {d}")

    # Deploy Copilot Prompts & CLI
    deployed_cp = set()
    current_agents_set = set(compiled_agent_files)
    for cp_prompt_dir in target_paths["copilot_prompts"]:
        try:
            cp_prompt_dir.mkdir(parents=True, exist_ok=True)
            key = f"copilot_prompts:{cp_prompt_dir}"
            prev_managed = set(manifest.get(key, []))

            for stale_agent in sorted(prev_managed - current_agents_set):
                stale_file = cp_prompt_dir / stale_agent
                if stale_file.exists():
                    stale_file.unlink()
                    print(f"  🧹 Pruned stale Copilot agent: {stale_file}")

            # Defensive cleanup for malformed dotfiles like .md.agent.md
            for bad_file in cp_prompt_dir.glob(".*.agent.md"):
                if bad_file.stat().st_size == 0:
                    bad_file.unlink()

            for agent_name in compiled_agent_files:
                shutil.copy2(COPILOT_AGENTS_DIR / agent_name, cp_prompt_dir / agent_name)

            manifest[key] = sorted(current_agents_set)
            deployed_cp.add(str(cp_prompt_dir))
        except Exception:
            pass

    for cp_cli_dir in target_paths["copilot_cli"]:
        try:
            cp_cli_dir.mkdir(parents=True, exist_ok=True)
            key = f"copilot_cli:{cp_cli_dir}"
            prev_managed = set(manifest.get(key, []))

            for stale_agent in sorted(prev_managed - current_agents_set):
                stale_file = cp_cli_dir / stale_agent
                if stale_file.exists():
                    stale_file.unlink()
                    print(f"  🧹 Pruned stale Copilot CLI agent: {stale_file}")

            for bad_file in cp_cli_dir.glob(".*.agent.md"):
                if bad_file.stat().st_size == 0:
                    bad_file.unlink()

            for agent_name in compiled_agent_files:
                cli_text = convert_model_for_cli(
                    (COPILOT_AGENTS_DIR / agent_name).read_text(encoding="utf-8")
                )
                (cp_cli_dir / agent_name).write_text(cli_text, encoding="utf-8")

            manifest[key] = sorted(current_agents_set)
            deployed_cp.add(str(cp_cli_dir))
        except Exception:
            pass

    save_manifest(manifest)

    for d in sorted(deployed_cp):
        print(f"  ✓ [Copilot Agents] -> {d}")

    # Register VS Code settings
    settings_file = target_paths["vscode_settings"]
    if settings_file:
        try:
            if settings_file.exists():
                with settings_file.open(encoding="utf-8") as f:
                    settings = json.load(f)
            else:
                settings_file.parent.mkdir(parents=True, exist_ok=True)
                settings = {}

            locations = settings.setdefault("chat.agentFilesLocations", {})
            for cp_dir in target_paths["copilot_prompts"]:
                locations[str(cp_dir)] = True

            with settings_file.open("w", encoding="utf-8") as f:
                json.dump(settings, f, indent=4)
                f.write("\n")
            print(f"  ✓ [VS Code Settings] -> Registered locations in {settings_file}")
        except Exception:
            pass

    print("\n✅ Build and Deployment Complete!")


if __name__ == "__main__":
    cli_args = parse_args()
    build_and_deploy(cli_args)
