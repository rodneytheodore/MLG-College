import json
import os
import re
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from utils.data import (
    load_teams,
    load_teams_by_conference,
    load_roster,
    load_scheme_cards,
    save_scheme_cards,
    load_settings,
    save_settings,
    is_admin,
    resolve_team,
    true_display_name,
    load_archived_scheme_cards,
    list_archived_scheme_card_years,
)
from utils.responses import send_ephemeral, send_ephemeral_followup
from utils.scheme_cards_render import build_scheme_cards_file
# NOTE: refresh_dashboard is imported lazily (inside the functions that use
# it, not here at module level) because cogs.scheduling itself imports from
# this module at import time (build_compact_scheme_card_embed,
# ExpandSchemeCardView). A top-level import here would create a circular
# import and crash the bot on startup.


# ---------- Option lists: (label, value) ----------

OFFENSE_SCHEME_OPTIONS = [(s, s) for s in [
    "Air Raid", "Spread", "Spread Option", "Option",
    "Pro Style", "Power Spread", "Pistol", "Multiple", "Run & Shoot", "Veer & Shoot",
]]
OFFENSE_TEMPO_OPTIONS = [(t, t) for t in ["Hurry Up / No Huddle", "Controlled / Deliberate", "Mixed / Situational"]]
RUN_PASS_OPTIONS = [(r, r) for r in ["Run Heavy (60%+ run)", "Balanced", "Pass Heavy (60%+ pass)"]]
PLAYBOOK_TYPE_OPTIONS = [
    ("Stock", "Stock"),
    ("Custom (<5 Formation Difference)", "Custom"),
    ("Full Custom (>=5 Formation Difference)", "Full Custom"),
]
PERSONNEL_GROUPINGS = [(g, g) for g in [
    "11 — 1 RB 1 TE",
    "12 — 1 RB 2 TE",
    "21 — 2 RB 1 TE",
    "22 — 2 RB 2 TE",
    "10 — 1 RB 0 TE",
    "20 — 2 RB 0 TE",
    "13 — 1 RB 3 TE",
]]
PERSONNEL_MAX_SELECT = 3

# CFB 27 offensive playbooks (team playbooks are named for the school). Discord
# dropdowns hold at most 25 options, so the picker is two-level: choose a
# group, then a playbook inside it. Group 0 is the alternate playbooks, the
# rest are the school playbooks split alphabetically into even chunks.
BASE_PLAYBOOK_ALTERNATES = [
    "Air Raid", "Go Go", "Multiple", "Option", "Pistol", "Power Spread",
    "Pro Style", "Run & Shoot", "Spread", "Spread Option", "Veer & Shoot",
]
BASE_PLAYBOOK_TEAMS = [
    "Air Force", "Akron", "Alabama", "Appalachian State", "Arizona", "Arizona State", "Arkansas",
    "Arkansas State", "Army", "Auburn", "Ball State", "Baylor", "Boise State", "Boston College",
    "Bowling Green", "Buffalo", "BYU", "California", "Central Michigan", "Charlotte", "Cincinnati",
    "Clemson", "Coastal Carolina", "Colorado", "Colorado State", "Delaware", "Duke", "East Carolina",
    "Eastern Michigan", "Florida", "Florida Atlantic", "Florida Int'l", "Florida State", "Fresno State",
    "Georgia", "Georgia Southern", "Georgia State", "Georgia Tech", "Hawaii", "Houston", "Illinois",
    "Indiana", "Iowa", "Iowa State", "Jacksonville State", "James Madison", "Kansas", "Kansas State",
    "Kennesaw State", "Kent State", "Kentucky", "Liberty", "Louisiana", "Louisiana Tech", "Louisville",
    "LSU", "Marshall", "Maryland", "Memphis", "Miami", "Miami (OH)", "Michigan", "Michigan State",
    "Middle Tennessee", "Minnesota", "Mississippi State", "Missouri", "Missouri State", "Navy", "NC State",
    "Nebraska", "Nevada", "New Mexico", "New Mexico State", "North Carolina", "North Dakota State",
    "North Texas", "Northern Illinois", "Northwestern", "Notre Dame", "Ohio", "Ohio State", "Oklahoma",
    "Oklahoma State", "Old Dominion", "Ole Miss", "Oregon", "Oregon State", "Penn State", "Pittsburgh",
    "Purdue", "Rice", "Rutgers", "Sacramento State", "Sam Houston", "San Diego State", "San Jose State",
    "SMU", "South Alabama", "South Carolina", "Southern Miss", "Stanford", "Syracuse", "TCU", "Temple",
    "Tennessee", "Texas", "Texas A&M", "Texas State", "Texas Tech", "Toledo", "Troy", "Tulane", "Tulsa",
    "UAB", "UCF", "UCLA", "UConn", "UL Monroe", "UMass", "UNLV", "USC", "USF", "Utah", "Utah State",
    "UTEP", "UTSA", "Vanderbilt", "Virginia", "Virginia Tech", "Wake Forest", "Washington",
    "Washington State", "West Virginia", "Western Kentucky", "Western Michigan", "Wisconsin", "Wyoming",
]


BASE_PLAYBOOK_ALL = BASE_PLAYBOOK_ALTERNATES + BASE_PLAYBOOK_TEAMS

# CFB 27 defensive playbooks (named for the front and coverage family).
DEFENSE_PLAYBOOK_ALL = [
    "3-2-6", "3-3-5", "3-3-5 Man", "3-3-5 Man Pressure", "3-3-5 Shell", "3-3-5 Three High",
    "3-3-5 Tite", "3-3-5 Zone", "3-3-5 Zone Pressure", "3-4", "3-4 Man", "3-4 Man Pressure",
    "3-4 Multiple", "3-4 Shell", "3-4 Zone", "3-4 Zone Pressure", "4-2-5", "4-2-5 Man",
    "4-2-5 Man Pressure", "4-2-5 Shell", "4-2-5 Zone", "4-2-5 Zone Pressure", "4-3", "4-3 Man",
    "4-3 Man Pressure", "4-3 Multiple", "4-3 Press Quarters", "4-3 Shell", "4-3 Zone",
    "4-3 Zone Pressure", "Multiple",
]

# Extra words the search also matches, for playbooks people call by another name.
def _build_defense_playbook_groups() -> list:
    """Defense playbooks grouped by base front, for the two-dropdown picker."""
    fronts = [("3-3-5 / 3-2-6", ("3-3-5", "3-2-6")), ("3-4", ("3-4",)), ("4-2-5", ("4-2-5",)),
              ("4-3", ("4-3",)), ("Multiple", ("Multiple",))]
    groups = []
    for label, prefixes in fronts:
        names = [n for n in DEFENSE_PLAYBOOK_ALL if n.startswith(prefixes)]
        groups.append((label, names))
    return groups


DEFENSE_PLAYBOOK_GROUPS = _build_defense_playbook_groups()


def _defense_playbook_group_for(value) -> int:
    for i, (_, names) in enumerate(DEFENSE_PLAYBOOK_GROUPS):
        if value in names:
            return i
    return 0


def _defense_playbook_selects(group_index, current, group_id=None, pick_id=None):
    """(front_select, playbook_select) for the defense base playbook picker."""
    group_index = max(0, min(int(group_index or 0), len(DEFENSE_PLAYBOOK_GROUPS) - 1))
    id_kwargs = lambda cid: {"custom_id": cid} if cid else {}
    group_select = discord.ui.Select(
        **id_kwargs(group_id),
        placeholder="1) Pick the front...",
        options=[
            discord.SelectOption(label=label, value=str(i), default=i == group_index)
            for i, (label, _) in enumerate(DEFENSE_PLAYBOOK_GROUPS)
        ],
    )
    pick_select = discord.ui.Select(
        **id_kwargs(pick_id),
        placeholder="2) Pick the base playbook...",
        options=[
            discord.SelectOption(label=name, value=name, default=name == current)
            for name in DEFENSE_PLAYBOOK_GROUPS[group_index][1]
        ],
    )
    return group_select, pick_select


BASE_PLAYBOOK_ALIASES = {
    "Florida Int'l": "florida international fiu",
    "Southern Miss": "southern mississippi",
    "UL Monroe": "louisiana monroe ulm",
    "UMass": "massachusetts",
    "UConn": "connecticut",
    "Ole Miss": "mississippi",
    "USC": "southern california",
    "BYU": "brigham young",
    "UCF": "central florida",
    "LSU": "louisiana state",
    "NC State": "north carolina state",
    "SMU": "southern methodist",
    "TCU": "texas christian",
    "UNLV": "nevada las vegas",
    "Pittsburgh": "pitt",
    "Appalachian State": "app state",
    "Miami": "miami florida hurricanes",
    "Miami (OH)": "miami ohio redhawks",
    "USF": "south florida",
}
BASE_PLAYBOOK_RESULT_LIMIT = 25  # Discord dropdown cap


def _norm_search(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", str(text).lower().replace("&", " and ")).strip()


def _search_base_playbooks(query: str, side: str = "offense") -> list:
    """Playbooks whose name (or alias) contains every word of the query."""
    tokens = _norm_search(query).split()
    if not tokens:
        return []
    results = []
    for name in (BASE_PLAYBOOK_ALL if side == "offense" else DEFENSE_PLAYBOOK_ALL):
        hay = _norm_search(f"{name} {BASE_PLAYBOOK_ALIASES.get(name, '')}")
        if all(t in hay for t in tokens):
            results.append(name)
    return results


def _base_playbook_result_select(matches: list, current, custom_id=None):
    kwargs = {"custom_id": custom_id} if custom_id else {}
    return discord.ui.Select(
        placeholder="Select the base playbook...",
        options=[
            discord.SelectOption(label=name[:100], value=name[:100], default=name == current)
            for name in matches[:BASE_PLAYBOOK_RESULT_LIMIT]
        ],
        **kwargs,
    )


def _search_result_text(query, matches: list) -> str:
    if not query:
        return "Press **Search**, then type part of the playbook name (for example `ore`, `air raid` or `4-3 zone`)."
    if not matches:
        return f"No playbooks match `{query}`. Press **Search** to try again."
    extra = ""
    if len(matches) > BASE_PLAYBOOK_RESULT_LIMIT:
        extra = f" Showing the first {BASE_PLAYBOOK_RESULT_LIMIT}; search again with more letters to narrow it."
    return f"{len(matches)} match(es) for `{query}`.{extra}"


class BasePlaybookSearchModal(discord.ui.Modal, title="Search Base Playbooks"):
    query = discord.ui.TextInput(
        label="Part of the playbook name", placeholder="e.g. ore, air raid, 4-3, zone",
        required=True, max_length=40,
    )

    def __init__(self, on_search, resume_cmd: str = "/set_offense_scheme"):
        super().__init__()
        self.on_search = on_search
        self.resume_cmd = resume_cmd

    async def on_submit(self, interaction: discord.Interaction):
        await self.on_search(interaction, str(self.query).strip())

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _on_scheme_view_error(interaction, "BasePlaybookSearchModal", error, self.resume_cmd)


from cogs.install_offense import (
    CORE_RUN_CONCEPTS, CORE_RUN_MAX_SELECT,
    PASS_QUICK_GAME, PASS_QUICK_MIN, PASS_QUICK_MAX,
    PASS_INTERMEDIATE, PASS_INTERMEDIATE_MIN, PASS_INTERMEDIATE_MAX,
    PASS_DEEP, PASS_DEEP_MIN, PASS_DEEP_MAX,
    DATA_DIR,
)

DEFENSE_SCHEME_OPTIONS = [(s, s) for s in [
    "4-3", "3-4", "3-3-5", "4-2-5", "3-2-6", "Multiple",
]]
COVERAGE_SHELL_OPTIONS = [(s, s) for s in ["Single High Safety", "Two High Safety", "Hybrid Safety Shell"]]
COVERAGE_TYPE_OPTIONS = [
    ("Man (C2 Man, C1, C0, Man Blitz)", "Man Coverage"),
    ("Zone (C3, Tampa 2, C4 Drop, Zone Blitz)", "Zone Coverage"),
    ("Match (C4, C3 Seam, C6, C9, C2 Sink)", "Match Coverage"),
]


OFFENSE_STEP_NAMES = [
    "Scheme", "Tempo", "Run/Pass Tendency", "Playbook Type", "Base Playbook", "Personnel Groupings",
]
DEFENSE_STEP_NAMES = ["Scheme", "Coverage Shell", "Coverage Type", "Base Playbook"]


EMBED_FIELD_LIMIT = 1024


def _trunc_field(value: str, limit: int = EMBED_FIELD_LIMIT) -> str:
    """Defensively keep an embed field value under Discord's 1024-char cap,
    even if older saved data (from before input was capped) is longer."""
    value = value or "Not set"
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "\u2026"


def _code(value: str, placeholder: str = "Not set") -> str:
    """Wraps a value in inline code formatting so it renders as a distinct
    monospace chip against its bold label -- Discord's real equivalent of
    a contrast/shadow effect, since embeds don't support custom CSS.
    Leaves placeholder text (e.g. 'Not set', 'Unknown') plain -- a code-chip
    reading 'Not set' looks like a bug, not a missing value. Never use this
    on URLs -- Discord suppresses link auto-parsing inside code spans."""
    if not value or value == placeholder:
        return value or placeholder
    return f"`{value}`"


def build_scheme_card_embed(team_info: dict, card: dict) -> discord.Embed:
    embed = discord.Embed(
        title=team_info["name"],
        color=int(team_info["color"], 16) if team_info.get("color") else discord.Color.default(),
    )
    logo = team_info.get("logoDark") or team_info.get("logo")
    if logo:
        embed.set_thumbnail(url=logo)

    offense = card.get("offense")
    if offense and offense.get("personnel"):
        header_line = f"**Coach:** {_code(offense.get('coach', 'Unknown'), 'Unknown')}"
        if offense.get("film"):
            # Deliberately NOT run through _code() -- see that function's
            # docstring, code spans would stop this from auto-linking.
            header_line += f"  \u2022  **Stream Link:** {offense['film']}"
        embed.description = header_line

        lines = [f"**Scheme:** {_code(offense.get('scheme', 'Not set'))}  \u2022  **Coaching Tree:** {_code(offense.get('coaching_tree', 'Not set'))}"]
        lines.append(f"**Playbook Type:** {_code(offense.get('playbook_type', 'Not set'))}  \u2022  **Base Playbook:** {_code(offense.get('base_playbook', 'Not set'))}")
        lines.append(f"**Personnel:** {_code(offense.get('personnel', 'Not set'))}")
        lines.append(f"**Tendency:** {_code(offense.get('run_pass', 'Not set'))}")
        lines.append(f"**Tempo:** {_code(offense.get('tempo', 'Not set'))}")
        embed.add_field(name="OFFENSE", value=_trunc_field("\n".join(lines)), inline=False)
        embed.add_field(name="Offense Summary", value=_trunc_field(offense.get("summary")), inline=False)

    defense = card.get("defense")
    if defense:
        lines = [f"**Scheme:** {_code(defense.get('scheme', 'Not set'))}  \u2022  **Identity:** {_code(defense.get('coverage_type', 'Not set'))}"]
        lines.append(f"**Coaching Tree:** {_code(defense.get('coaching_tree', 'Not set'))}  \u2022  **Shell:** {_code(defense.get('coverage_shell', 'Not set'))}")
        if defense.get("base_playbook"):
            lines.append(f"**Base Playbook:** {_code(defense['base_playbook'])}")
        embed.add_field(name="DEFENSE", value=_trunc_field("\n".join(lines)), inline=False)
        embed.add_field(name="Defense Summary", value=_trunc_field(defense.get("summary")), inline=False)

    if card.get("last_updated"):
        embed.set_footer(text=f"Last updated: {card['last_updated']}")

    return embed


def build_compact_scheme_card_embed(team_info: dict, card: dict) -> discord.Embed:
    """Short summary version shown in the scheme cards channel — full detail
    is only shown when the buttons are clicked."""
    embed = discord.Embed(
        title=team_info["name"],
        color=int(team_info["color"], 16) if team_info.get("color") else discord.Color.default(),
    )
    logo = team_info.get("logoDark") or team_info.get("logo")
    if logo:
        embed.set_thumbnail(url=logo)

    offense = card.get("offense")
    defense = card.get("defense")

    coach_val = card.get("submitted_by", "Unknown")
    offense_val = offense.get("scheme") if offense else None
    defense_val = defense.get("scheme") if defense else None

    label_w = 9   # "Offense: " = 9 chars
    val_w   = 25  # fixed value column width

    lines = [
        f"`{'Coach:':<{label_w}}{coach_val:<{val_w}}`",
        f"`{'Offense:':<{label_w}}{(offense_val or 'Not set'):<{val_w}}`",
        f"`{'Defense:':<{label_w}}{(defense_val or 'Not set'):<{val_w}}`",
    ]

    embed.description = "\n".join(lines)

    if card.get("last_updated"):
        embed.set_footer(text=f"Last updated: {card['last_updated']}")

    return embed


def _build_offense_install_embed(team_info: dict, install: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"{team_info['name']} — Offensive Install",
        color=int(team_info.get("color", "C9A227"), 16),
    )
    logo = team_info.get("logoDark") or team_info.get("logo")
    if logo:
        embed.set_thumbnail(url=logo)

    def fmt(items: list) -> str:
        return "\n".join(f"`{i+1:02d}` {v}" for i, v in enumerate(items)) or "\u200b"

    formations = install.get("formations", [])
    left_val  = "\n".join(f"`{i+1:02d}` {f}" for i, f in enumerate(formations[:8]))
    right_val = "\n".join(f"`{i+9:02d}` {f}" for i, f in enumerate(formations[8:])) or "\u200b"

    embed.add_field(name="Base Formations", value=left_val, inline=True)
    embed.add_field(name="\u200b", value=right_val, inline=True)
    embed.add_field(name="\u200b", value="\u200b", inline=False)
    embed.add_field(name="Run Concepts", value=fmt(install.get("run_concepts", [])), inline=True)
    embed.add_field(name="Quick Pass", value=fmt(install.get("quick_pass", [])), inline=True)
    embed.add_field(name="\u200b", value="\u200b", inline=False)
    embed.add_field(name="Intermediate Pass", value=fmt(install.get("intermediate_pass", [])), inline=True)
    embed.add_field(name="Deep Pass", value=fmt(install.get("deep_pass", [])), inline=True)
    if install.get("last_updated"):
        embed.set_footer(text=f"Last updated: {install['last_updated']}")
    return embed


def _build_defense_install_embed(team_info: dict, install: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"{team_info['name']} — Defensive Install",
        color=int(team_info.get("color", "BA0C2F"), 16),
    )
    logo = team_info.get("logoDark") or team_info.get("logo")
    if logo:
        embed.set_thumbnail(url=logo)

    def fmt(items: list) -> str:
        return "\n".join(f"`{i+1:02d}` {v}" for i, v in enumerate(items)) or "\u200b"

    embed.add_field(name="Base Formations", value=fmt(install.get("formations", [])), inline=True)
    embed.add_field(name="Sub Packages", value=fmt(install.get("sub_packages", [])), inline=True)
    embed.add_field(name="\u200b", value="\u200b", inline=False)
    embed.add_field(name="Base Coverages", value=fmt(install.get("coverages", [])), inline=True)
    embed.add_field(name="Pressure Packages", value=fmt(install.get("pressures", [])), inline=True)
    if install.get("last_updated"):
        embed.set_footer(text=f"Last updated: {install['last_updated']}")
    return embed


class ExpandSchemeCardView(discord.ui.View):
    """Persistent buttons on each scheme card post in the channel."""

    def __init__(self, abbr: str):
        super().__init__(timeout=None)
        self.abbr = abbr

        btn_scheme = discord.ui.Button(
            label="Full Scheme Card",
            style=discord.ButtonStyle.primary,
            custom_id=f"expand_scheme:{abbr}",
            row=0,
        )
        btn_scheme.callback = self._on_scheme_click
        self.add_item(btn_scheme)

        btn_off = discord.ui.Button(
            label="Offensive Install",
            style=discord.ButtonStyle.secondary,
            custom_id=f"off_install:{abbr}",
            row=0,
        )
        btn_off.callback = self._on_offense_click
        self.add_item(btn_off)

        btn_def = discord.ui.Button(
            label="Defensive Install",
            style=discord.ButtonStyle.secondary,
            custom_id=f"def_install:{abbr}",
            row=0,
        )
        btn_def.callback = self._on_defense_click
        self.add_item(btn_def)

    async def _on_scheme_click(self, interaction: discord.Interaction):
        cards = load_scheme_cards()
        card = cards.get(self.abbr)
        if not card or (not card.get("offense") and not card.get("defense")):
            await interaction.response.send_message("No scheme card set yet for this team.", ephemeral=True)
            return
        teams = load_teams()
        embed = build_scheme_card_embed(teams[self.abbr], card)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _on_offense_click(self, interaction: discord.Interaction):
        from cogs.install_offense import load_offense_installs
        installs = load_offense_installs()
        install = installs.get(self.abbr)
        if not install:
            await interaction.response.send_message("No offensive install submitted yet.", ephemeral=True)
            return
        teams = load_teams()
        embed = _build_offense_install_embed(teams.get(self.abbr, {}), install)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _on_defense_click(self, interaction: discord.Interaction):
        from cogs.install_defense import load_defense_installs
        installs = load_defense_installs()
        install = installs.get(self.abbr)
        if not install:
            await interaction.response.send_message("No defensive install submitted yet.", ephemeral=True)
            return
        teams = load_teams()
        embed = _build_defense_install_embed(teams.get(self.abbr, {}), install)
        await interaction.response.send_message(embed=embed, ephemeral=True)


class SchemeCardsConferenceSelectView(discord.ui.View):
    """Persistent dropdown shown under a conference's scheme cards table
    image, letting anyone pick a team to pull up its full scheme card /
    installs ephemerally — reuses ExpandSchemeCardView's existing buttons
    rather than duplicating that reveal logic."""

    def __init__(self, conf_name: str, teams: list):
        super().__init__(timeout=None)
        self.conf_name = conf_name

        # Discord caps a select at 25 options; conferences bigger than that
        # (none currently are) would need to be split across multiple
        # selects, which isn't implemented here.
        options = [
            discord.SelectOption(label=t["name"][:100], value=t["abbr"].upper())
            for t in teams[:25]
        ]
        select = discord.ui.Select(
            placeholder=f"View a {conf_name} team's scheme card / installs...",
            custom_id=f"scheme_conf_select:{conf_name}",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        abbr = interaction.data["values"][0]
        teams = load_teams()
        team_name = teams.get(abbr, {}).get("name", abbr)
        view = ExpandSchemeCardView(abbr=abbr)
        await interaction.response.send_message(
            f"**{team_name}** — pick what you'd like to view:", view=view, ephemeral=True,
        )


def build_step_prompt(step_names: list[str], index: int, label: str) -> str:
    total = len(step_names)
    text = f"**(Part 2 of 2) Step {index + 1}/{total} — Pick your {label.lower()}:**"
    return text


# ---------- Persisted wizard drafts ----------
#
# The Set Offense/Defense Scheme wizards used to hold all progress in a
# plain Python object (OffenseWizard/DefenseWizard) tied to a timeout=180
# view. That meant a bot restart -- or just clicking "Confirm Selection"
# after the process had restarted for any other reason -- left a dead
# button with nothing server-side to catch the click, producing Discord's
# generic "didn't respond in time" error. This mirrors the same fix
# already applied to /install_offense and /install_defense: every step
# writes its progress to disk before showing the next control, and every
# control is a persistent (timeout=None), custom_id-based view read fresh
# from disk -- so a restart at any point leaves a resumable, clickable
# control instead of a dead one. See SchemeCards.register_active_views().

def load_scheme_card_drafts() -> dict:
    path = os.path.join(DATA_DIR, "scheme_card_drafts.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def save_scheme_card_drafts(data: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "scheme_card_drafts.json")
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def _draft_key(kind: str, abbr: str) -> str:
    # Composite key so a team owner can have an in-progress offense draft
    # and an in-progress defense draft at the same time without colliding.
    return f"{abbr}:{kind}"


def _steps_for(kind: str) -> list:
    return OffenseWizardSteps if kind == "offense" else DefenseWizardSteps


def _step_names_for(kind: str) -> list:
    return OFFENSE_STEP_NAMES if kind == "offense" else DEFENSE_STEP_NAMES


async def _guard_scheme_owner(interaction: discord.Interaction, abbr: str) -> bool:
    roster = load_roster()
    owner_id = (roster.get(abbr) or {}).get("user_id")
    if owner_id != interaction.user.id:
        await interaction.response.send_message(
            "Only the team owner who started this can use it. Run the command yourself to start your own.",
            ephemeral=True,
        )
        return False
    return True


async def _on_scheme_view_error(interaction: discord.Interaction, source: str, error: Exception, resume_cmd: str):
    import traceback
    print(f"[scheme_cards] {source} error: {error!r}")
    traceback.print_exc()
    message = f"Something went wrong with that step. Please run `{resume_cmd}` again."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


OffenseWizardSteps = [
    ("scheme", OFFENSE_SCHEME_OPTIONS),
    ("tempo", OFFENSE_TEMPO_OPTIONS),
    ("run_pass", RUN_PASS_OPTIONS),
    ("playbook_type", PLAYBOOK_TYPE_OPTIONS),
]
DefenseWizardSteps = [
    ("scheme", DEFENSE_SCHEME_OPTIONS),
    ("coverage_shell", COVERAGE_SHELL_OPTIONS),
    ("coverage_type", COVERAGE_TYPE_OPTIONS),
]


# ---------- Generic single-select dropdown step (persistent, disk-backed) ----------

class PersistentSchemeChoiceStepView(discord.ui.View):
    """A select menu where picking one option advances the wizard. Persistent
    (timeout=None) and reads/writes its progress from scheme_card_drafts.json
    so it keeps working across a bot restart."""

    def __init__(self, kind: str, abbr: str, step_index: int):
        super().__init__(timeout=None)
        self.kind = kind
        self.abbr = abbr
        self.step_index = step_index
        field_key, choices = _steps_for(kind)[step_index]
        step_name = _step_names_for(kind)[step_index]

        drafts = load_scheme_card_drafts()
        draft = drafts.get(_draft_key(kind, abbr)) or {}
        selected_value = draft.get("data", {}).get(field_key)

        self.select = discord.ui.Select(
            custom_id=f"sc_select:{kind}:{abbr}:{step_index}",
            placeholder=f"Select your {step_name.lower()}...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=label[:100], value=value[:100], default=value == selected_value)
                for label, value in choices
            ],
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

        if step_index > 0:
            back_btn = discord.ui.Button(
                label="← Back", style=discord.ButtonStyle.secondary,
                custom_id=f"sc_back:{kind}:{abbr}:{step_index}",
            )
            back_btn.callback = self._on_back
            self.add_item(back_btn)

    @staticmethod
    def content_for(kind: str, step_index: int) -> str:
        step_names = _step_names_for(kind)
        return build_step_prompt(step_names, step_index, step_names[step_index])

    async def _on_select(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        value = self.select.values[0]
        key = _draft_key(self.kind, self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.setdefault(key, {"kind": self.kind, "data": {}, "step_index": self.step_index})
        field_key = _steps_for(self.kind)[self.step_index][0]
        draft["data"][field_key] = value
        next_index = self.step_index + 1
        draft["step_index"] = next_index
        drafts[key] = draft
        save_scheme_card_drafts(drafts)

        steps = _steps_for(self.kind)
        if next_index < len(steps):
            view = PersistentSchemeChoiceStepView(self.kind, self.abbr, next_index)
            await interaction.response.edit_message(content=view.content_for(self.kind, next_index), view=view)
        elif self.kind == "offense":
            view = PersistentBasePlaybookStepView(self.abbr)
            await interaction.response.edit_message(content=view.content_for(), view=view)
        else:
            view = PersistentDefensePlaybookStepView(self.abbr)
            await interaction.response.edit_message(content=view.content_for(), view=view)

    async def _on_back(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        prev_index = self.step_index - 1
        key = _draft_key(self.kind, self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.get(key)
        if draft is not None:
            draft["step_index"] = prev_index
            drafts[key] = draft
            save_scheme_card_drafts(drafts)
        view = PersistentSchemeChoiceStepView(self.kind, self.abbr, prev_index)
        await interaction.response.edit_message(content=view.content_for(self.kind, prev_index), view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        resume_cmd = "/set_offense_scheme" if self.kind == "offense" else "/set_defense_scheme"
        await _on_scheme_view_error(interaction, "PersistentSchemeChoiceStepView", error, resume_cmd)


# ---------- Personnel groupings: multi-select dropdown, max 3 (offense only, final step) ----------

class PersistentPersonnelStepView(discord.ui.View):
    """The offense wizard's final step. Persistent and disk-backed, same as
    PersistentSchemeChoiceStepView above."""

    def __init__(self, abbr: str):
        super().__init__(timeout=None)
        self.abbr = abbr
        self.values_order = [value for _, value in PERSONNEL_GROUPINGS]

        drafts = load_scheme_card_drafts()
        draft = drafts.get(_draft_key("offense", abbr)) or {}
        preselected = draft.get("personnel_selected") or []
        preselected_set = set(preselected)

        self.select = discord.ui.Select(
            custom_id=f"sc_personnel_select:{abbr}",
            placeholder=f"Select 1-{PERSONNEL_MAX_SELECT} personnel groupings...",
            min_values=1,
            max_values=min(PERSONNEL_MAX_SELECT, len(PERSONNEL_GROUPINGS)),
            options=[
                discord.SelectOption(label=lbl[:100], value=val[:100], default=val in preselected_set)
                for lbl, val in PERSONNEL_GROUPINGS
            ],
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

        if preselected:
            ordered = sorted(preselected, key=self.values_order.index)
            preview = ", ".join(ordered)
            self.select.placeholder = preview[:92] + "..." if len(preview) > 95 else preview

        back_btn = discord.ui.Button(
            label="← Back", style=discord.ButtonStyle.secondary,
            custom_id=f"sc_personnel_back:{abbr}",
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

        confirm_btn = discord.ui.Button(
            label="Confirm Selection", style=discord.ButtonStyle.success,
            custom_id=f"sc_personnel_confirm:{abbr}",
        )
        confirm_btn.callback = self._on_confirm_click
        self.add_item(confirm_btn)

    @staticmethod
    def content_for() -> str:
        return (
            f"**(Part 2 of 2) Step 6/6 — Select your primary personnel groupings** "
            f"(up to {PERSONNEL_MAX_SELECT}, then confirm):"
        )

    async def _on_select(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        selected = self.select.values
        key = _draft_key("offense", self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.setdefault(key, {"kind": "offense", "data": {}, "step_index": len(OffenseWizardSteps) + 1})
        draft["personnel_selected"] = selected
        drafts[key] = draft
        save_scheme_card_drafts(drafts)

        ordered = sorted(selected, key=self.values_order.index)
        preview = ", ".join(ordered)
        self.select.placeholder = preview[:92] + "..." if len(preview) > 95 else preview
        await interaction.response.edit_message(view=self)

    async def _on_confirm_click(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        drafts = load_scheme_card_drafts()
        draft = drafts.get(_draft_key("offense", self.abbr)) or {}
        selected = draft.get("personnel_selected") or []
        if not selected:
            await interaction.response.send_message("Select at least 1 option first.", ephemeral=True)
            return
        await _save_offense(interaction, self.abbr, draft)

    async def _on_back(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        key = _draft_key("offense", self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.get(key)
        if draft is not None:
            draft["step_index"] = len(OffenseWizardSteps)
            drafts[key] = draft
            save_scheme_card_drafts(drafts)
        view = PersistentBasePlaybookStepView(self.abbr)
        await interaction.response.edit_message(content=view.content_for(), view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "PersistentPersonnelStepView", error, "/set_offense_scheme")


# ---------- Base playbook: two-level dropdown (offense, between Playbook Type and Personnel) ----------

class PersistentBasePlaybookStepView(discord.ui.View):
    """Search for the playbook by name, then pick it from the matches. Used by
    both wizards (offense: before personnel, defense: the final step).
    Persistent and disk-backed like the other wizard steps: the last search
    text lives in the draft, so the match list is rebuilt after a restart."""

    def __init__(self, abbr: str, kind: str = "offense"):
        super().__init__(timeout=None)
        self.abbr = abbr
        self.kind = kind
        prefix = "sc_bp" if kind == "offense" else "sc_dbp"
        draft = load_scheme_card_drafts().get(_draft_key(kind, abbr)) or {}
        self.query = draft.get("bp_query") or ""
        self.current = (draft.get("data") or {}).get("base_playbook")
        self.matches = _search_base_playbooks(self.query, kind) if self.query else []

        if self.matches:
            self.pick = _base_playbook_result_select(self.matches, self.current, f"{prefix}_pick:{abbr}")
            self.pick.callback = self._on_pick
            self.add_item(self.pick)

        search_btn = discord.ui.Button(
            label="Search again" if self.query else "Search playbooks",
            style=discord.ButtonStyle.primary, custom_id=f"{prefix}_search:{abbr}",
        )
        search_btn.callback = self._on_search_click
        self.add_item(search_btn)

        back_btn = discord.ui.Button(
            label="\u2190 Back", style=discord.ButtonStyle.secondary, custom_id=f"{prefix}_back:{abbr}",
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

    @property
    def resume_cmd(self) -> str:
        return "/set_offense_scheme" if self.kind == "offense" else "/set_defense_scheme"

    def content_for(self) -> str:
        names = _step_names_for(self.kind)
        text = build_step_prompt(names, len(_steps_for(self.kind)), "Base Playbook")
        text += "\n" + _search_result_text(self.query, self.matches)
        if self.current:
            text += f"\nCurrent pick: `{self.current}`"
        return text

    async def _on_search_click(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        await interaction.response.send_modal(BasePlaybookSearchModal(self._on_search, self.resume_cmd))

    async def _on_search(self, interaction: discord.Interaction, query: str):
        key = _draft_key(self.kind, self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.setdefault(key, {"kind": self.kind, "data": {}, "step_index": len(_steps_for(self.kind))})
        draft["bp_query"] = query
        drafts[key] = draft
        save_scheme_card_drafts(drafts)
        view = PersistentBasePlaybookStepView(self.abbr, self.kind)
        await interaction.response.edit_message(content=view.content_for(), view=view)

    async def _on_pick(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        value = self.pick.values[0]
        key = _draft_key(self.kind, self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.setdefault(key, {"kind": self.kind, "data": {}})
        draft.setdefault("data", {})["base_playbook"] = value
        draft.pop("bp_query", None)
        if self.kind == "offense":
            draft["step_index"] = len(OffenseWizardSteps) + 1
            drafts[key] = draft
            save_scheme_card_drafts(drafts)
            view = PersistentPersonnelStepView(self.abbr)
            await interaction.response.edit_message(content=view.content_for(), view=view)
        else:
            drafts[key] = draft
            save_scheme_card_drafts(drafts)
            await _save_defense(interaction, self.abbr)

    async def _on_back(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        prev_index = len(_steps_for(self.kind)) - 1
        key = _draft_key(self.kind, self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.get(key)
        if draft is not None:
            draft["step_index"] = prev_index
            draft.pop("bp_query", None)
            drafts[key] = draft
            save_scheme_card_drafts(drafts)
        view = PersistentSchemeChoiceStepView(self.kind, self.abbr, prev_index)
        await interaction.response.edit_message(content=view.content_for(self.kind, prev_index), view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "PersistentBasePlaybookStepView", error, self.resume_cmd)


class PersistentDefensePlaybookStepView(discord.ui.View):
    """Defense final step: pick the front, then the playbook inside it.
    Persistent and disk-backed like the other wizard steps; picking the
    playbook saves the card."""

    def __init__(self, abbr: str, group_index: int = None):
        super().__init__(timeout=None)
        self.abbr = abbr
        draft = load_scheme_card_drafts().get(_draft_key("defense", abbr)) or {}
        current = (draft.get("data") or {}).get("base_playbook")
        if group_index is None:
            group_index = draft.get("bp_group")
        if group_index is None:
            group_index = _defense_playbook_group_for(current)

        self.group_select, self.pick = _defense_playbook_selects(
            group_index, current, f"sc_dbp_group:{abbr}", f"sc_dbp_pick:{abbr}",
        )
        self.group_select.callback = self._on_group
        self.pick.callback = self._on_pick
        self.add_item(self.group_select)
        self.add_item(self.pick)

        back_btn = discord.ui.Button(
            label="\u2190 Back", style=discord.ButtonStyle.secondary, custom_id=f"sc_dbp_back:{abbr}",
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

    @staticmethod
    def content_for() -> str:
        return build_step_prompt(DEFENSE_STEP_NAMES, len(DefenseWizardSteps), "Base Playbook") + "\nPick the front first, then the playbook."

    async def _on_group(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        idx = int(self.group_select.values[0])
        key = _draft_key("defense", self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.setdefault(key, {"kind": "defense", "data": {}, "step_index": len(DefenseWizardSteps)})
        draft["bp_group"] = idx
        drafts[key] = draft
        save_scheme_card_drafts(drafts)
        view = PersistentDefensePlaybookStepView(self.abbr, idx)
        await interaction.response.edit_message(content=view.content_for(), view=view)

    async def _on_pick(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        key = _draft_key("defense", self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.setdefault(key, {"kind": "defense", "data": {}})
        draft.setdefault("data", {})["base_playbook"] = self.pick.values[0]
        draft.pop("bp_group", None)
        drafts[key] = draft
        save_scheme_card_drafts(drafts)
        await _save_defense(interaction, self.abbr)

    async def _on_back(self, interaction: discord.Interaction):
        if not await _guard_scheme_owner(interaction, self.abbr):
            return
        prev_index = len(DefenseWizardSteps) - 1
        key = _draft_key("defense", self.abbr)
        drafts = load_scheme_card_drafts()
        draft = drafts.get(key)
        if draft is not None:
            draft["step_index"] = prev_index
            draft.pop("bp_group", None)
            drafts[key] = draft
            save_scheme_card_drafts(drafts)
        view = PersistentSchemeChoiceStepView("defense", self.abbr, prev_index)
        await interaction.response.edit_message(content=view.content_for("defense", prev_index), view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "PersistentDefensePlaybookStepView", error, "/set_defense_scheme")


async def _save_offense(interaction: discord.Interaction, abbr: str, draft: dict):
    selected = draft.get("personnel_selected") or []
    data = dict(draft.get("data", {}))
    data["personnel"] = ", ".join(selected)

    cards = load_scheme_cards()
    card = cards.setdefault(abbr, {})
    card["offense"] = data
    card["submitted_by"] = true_display_name(interaction.user)
    card["last_updated"] = datetime.now(timezone.utc).strftime("%B %d, %Y")
    save_scheme_cards(cards)

    drafts = load_scheme_card_drafts()
    drafts.pop(_draft_key("offense", abbr), None)
    save_scheme_card_drafts(drafts)

    teams = load_teams()
    team_name = teams.get(abbr, {}).get("name", abbr)
    await interaction.response.edit_message(
        content=f"✅ Offense scheme saved for **{team_name}**.", view=None,
    )

    cog = interaction.client.get_cog("SchemeCards")
    if cog is not None:
        await cog.refresh_scheme_cards_channel()
    from cogs.scheduling import refresh_dashboard
    await refresh_dashboard(interaction.client)


async def _save_defense(interaction: discord.Interaction, abbr: str):
    key = _draft_key("defense", abbr)
    drafts = load_scheme_card_drafts()
    draft = drafts.get(key) or {}
    data = dict(draft.get("data", {}))

    cards = load_scheme_cards()
    card = cards.setdefault(abbr, {})
    card["defense"] = data
    card["submitted_by"] = true_display_name(interaction.user)
    card["last_updated"] = datetime.now(timezone.utc).strftime("%B %d, %Y")
    save_scheme_cards(cards)

    drafts.pop(key, None)
    save_scheme_card_drafts(drafts)

    teams = load_teams()
    team_name = teams.get(abbr, {}).get("name", abbr)
    await interaction.response.edit_message(
        content=f"✅ Defense scheme saved for **{team_name}**.", view=None,
    )

    cog = interaction.client.get_cog("SchemeCards")
    if cog is not None:
        await cog.refresh_scheme_cards_channel()
    from cogs.scheduling import refresh_dashboard
    await refresh_dashboard(interaction.client)


# ---------- Initial detail modals (popup text fields, shown first) ----------

class OffenseDetailsModal(discord.ui.Modal, title="Offense Details (Part 1 of 2)"):
    coaching_tree = discord.ui.TextInput(label="Coaching Tree (1 or 2 coaches)", required=True, max_length=100)
    summary = discord.ui.TextInput(label="Summary", style=discord.TextStyle.paragraph, required=True, max_length=1000)
    film = discord.ui.TextInput(label="Stream Link (Twitch, YouTube, etc.)", required=True, max_length=300)

    def __init__(self, cog: "SchemeCards", abbr: str):
        super().__init__()
        self.cog = cog
        self.abbr = abbr

    async def on_submit(self, interaction: discord.Interaction):
        base_data = {
            "coach": true_display_name(interaction.user),
            "coaching_tree": str(self.coaching_tree),
            "summary": str(self.summary),
            "film": str(self.film),
        }
        key = _draft_key("offense", self.abbr)
        drafts = load_scheme_card_drafts()
        drafts[key] = {"kind": "offense", "data": base_data, "step_index": 0}
        save_scheme_card_drafts(drafts)

        view = PersistentSchemeChoiceStepView("offense", self.abbr, 0)
        await interaction.response.send_message(
            view.content_for("offense", 0), view=view, ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _on_scheme_view_error(interaction, "OffenseDetailsModal", error, "/set_offense_scheme")


class DefenseDetailsModal(discord.ui.Modal, title="Defense Details (Part 1 of 2)"):
    coaching_tree = discord.ui.TextInput(label="Coaching Tree (1 or 2 coaches)", required=True, max_length=100)
    summary = discord.ui.TextInput(label="Summary", style=discord.TextStyle.paragraph, required=True, max_length=1000)

    def __init__(self, cog: "SchemeCards", abbr: str):
        super().__init__()
        self.cog = cog
        self.abbr = abbr

    async def on_submit(self, interaction: discord.Interaction):
        base_data = {"coaching_tree": str(self.coaching_tree), "summary": str(self.summary)}
        key = _draft_key("defense", self.abbr)
        drafts = load_scheme_card_drafts()
        drafts[key] = {"kind": "defense", "data": base_data, "step_index": 0}
        save_scheme_card_drafts(drafts)

        view = PersistentSchemeChoiceStepView("defense", self.abbr, 0)
        await interaction.response.send_message(
            view.content_for("defense", 0), view=view, ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _on_scheme_view_error(interaction, "DefenseDetailsModal", error, "/set_defense_scheme")



# ---------- /edit_scheme_card: change one part of an existing card ----------
# Short-lived (5 min) ephemeral views, not persistent: an edit is a single
# pick, so if the bot restarts mid-edit the user just runs the command again.

EDIT_FIELDS = {
    "offense": [
        ("Scheme", "scheme", OFFENSE_SCHEME_OPTIONS),
        ("Tempo", "tempo", OFFENSE_TEMPO_OPTIONS),
        ("Run/Pass Tendency", "run_pass", RUN_PASS_OPTIONS),
        ("Playbook Type", "playbook_type", PLAYBOOK_TYPE_OPTIONS),
        ("Personnel Groupings", "personnel", PERSONNEL_GROUPINGS),
        ("Base Playbook", "base_playbook", None),
        ("Coaching Tree / Summary / Stream Link", "details", None),
    ],
    "defense": [
        ("Scheme", "scheme", DEFENSE_SCHEME_OPTIONS),
        ("Coverage Shell", "coverage_shell", COVERAGE_SHELL_OPTIONS),
        ("Coverage Type", "coverage_type", COVERAGE_TYPE_OPTIONS),
        ("Base Playbook", "base_playbook", None),
        ("Coaching Tree / Summary", "details", None),
    ],
}


async def _guard_edit_user(interaction: discord.Interaction, user_id: int) -> bool:
    if interaction.user.id != user_id:
        await interaction.response.send_message(
            "That edit menu belongs to someone else. Run `/edit_scheme_card` yourself.",
            ephemeral=True,
        )
        return False
    return True


def _apply_scheme_edit(abbr: str, side: str, updates: dict) -> bool:
    """Merges `updates` into the saved card. Returns False if the card is gone."""
    cards = load_scheme_cards()
    card = cards.get(abbr)
    if not card or not card.get(side):
        return False
    card[side].update(updates)
    card["last_updated"] = datetime.now(timezone.utc).strftime("%B %d, %Y")
    cards[abbr] = card
    save_scheme_cards(cards)
    return True


async def _refresh_after_scheme_edit(bot: commands.Bot):
    cog = bot.get_cog("SchemeCards")
    if cog is not None:
        await cog.refresh_scheme_cards_channel()
    from cogs.scheduling import refresh_dashboard
    await refresh_dashboard(bot)


class EditSchemeChoiceView(discord.ui.View):
    """Second step: pick the new value for a dropdown-style field."""

    def __init__(self, user_id: int, abbr: str, side: str, field_key: str, label: str, choices: list, current):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.abbr = abbr
        self.side = side
        self.field_key = field_key
        self.label = label
        multi = field_key == "personnel"
        current_set = {c.strip() for c in str(current or "").split(",")} if multi else {current}
        self.select = discord.ui.Select(
            placeholder=f"New {label.lower()}..." if not multi else f"Pick 1-{PERSONNEL_MAX_SELECT} personnel groupings...",
            min_values=1,
            max_values=PERSONNEL_MAX_SELECT if multi else 1,
            options=[
                discord.SelectOption(label=lbl[:100], value=val[:100], default=val in current_set)
                for lbl, val in choices
            ],
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        values = self.select.values
        new_value = ", ".join(values) if self.field_key == "personnel" else values[0]
        if not _apply_scheme_edit(self.abbr, self.side, {self.field_key: new_value}):
            await interaction.response.edit_message(content="That scheme card no longer exists.", view=None)
            return
        team_name = load_teams().get(self.abbr, {}).get("name", self.abbr)
        await interaction.response.edit_message(
            content=f"\u2705 Updated **{team_name}**'s {self.side} **{self.label.lower()}** to `{new_value}`.",
            view=None,
        )
        await _refresh_after_scheme_edit(interaction.client)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "EditSchemeChoiceView", error, "/edit_scheme_card")


class EditSchemeDetailsModal(discord.ui.Modal, title="Edit Scheme Details"):
    """Text fields, pre-filled with what's saved now."""

    def __init__(self, abbr: str, side: str, current: dict):
        super().__init__()
        self.abbr = abbr
        self.side = side
        self.inputs = {}
        specs = [("coaching_tree", "Coaching Tree (1 or 2 coaches)", 100, discord.TextStyle.short)]
        specs.append(("summary", "Summary", 1000, discord.TextStyle.paragraph))
        if side == "offense":
            specs.append(("film", "Stream Link (Twitch, YouTube, etc.)", 300, discord.TextStyle.short))
        for key, label, max_len, style in specs:
            item = discord.ui.TextInput(
                label=label, style=style, required=True, max_length=max_len,
                default=(current.get(key) or "")[:max_len] or None,
            )
            self.inputs[key] = item
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        updates = {key: str(item) for key, item in self.inputs.items()}
        if not _apply_scheme_edit(self.abbr, self.side, updates):
            await interaction.response.send_message("That scheme card no longer exists.", ephemeral=True)
            return
        team_name = load_teams().get(self.abbr, {}).get("name", self.abbr)
        await interaction.response.send_message(
            f"\u2705 Updated **{team_name}**'s {self.side} details.", ephemeral=True,
        )
        await _refresh_after_scheme_edit(interaction.client)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _on_scheme_view_error(interaction, "EditSchemeDetailsModal", error, "/edit_scheme_card")


class EditBasePlaybookView(discord.ui.View):
    """Search-then-pick base playbook editor for /edit_scheme_card."""

    def __init__(self, user_id: int, abbr: str, current, query: str = "", side: str = "offense", group_index: int = None):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.abbr = abbr
        self.current = current
        self.query = query
        self.side = side
        self.matches = _search_base_playbooks(query, side) if query and side == "offense" else []

        if side == "defense":
            # Defense playbooks are picked front first, then playbook (no search).
            if group_index is None:
                group_index = _defense_playbook_group_for(current)
            self.group_select, self.pick = _defense_playbook_selects(group_index, current)
            self.group_select.callback = self._on_group
            self.pick.callback = self._on_pick
            self.add_item(self.group_select)
            self.add_item(self.pick)
            return

        if self.matches:
            self.pick = _base_playbook_result_select(self.matches, current)
            self.pick.callback = self._on_pick
            self.add_item(self.pick)

        search_btn = discord.ui.Button(
            label="Search again" if query else "Search playbooks", style=discord.ButtonStyle.primary,
        )
        search_btn.callback = self._on_search_click
        self.add_item(search_btn)

    async def _on_group(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        view = EditBasePlaybookView(
            self.user_id, self.abbr, self.current, side="defense", group_index=int(self.group_select.values[0]),
        )
        await interaction.response.edit_message(content=view.content_for(), view=view)

    def content_for(self) -> str:
        if self.side == "defense":
            text = "Pick the new **base playbook**: front first, then the playbook."
            if self.current:
                text += f"\nCurrent: `{self.current}`"
            return text
        text = "Pick the new **base playbook**.\n" + _search_result_text(self.query, self.matches)
        if self.current:
            text += f"\nCurrent: `{self.current}`"
        return text

    async def _on_search_click(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        await interaction.response.send_modal(BasePlaybookSearchModal(self._on_search, "/edit_scheme_card"))

    async def _on_search(self, interaction: discord.Interaction, query: str):
        view = EditBasePlaybookView(self.user_id, self.abbr, self.current, query, self.side)
        await interaction.response.edit_message(content=view.content_for(), view=view)

    async def _on_pick(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        value = self.pick.values[0]
        if not _apply_scheme_edit(self.abbr, self.side, {"base_playbook": value}):
            await interaction.response.edit_message(content="That scheme card no longer exists.", view=None)
            return
        team_name = load_teams().get(self.abbr, {}).get("name", self.abbr)
        await interaction.response.edit_message(
            content=f"\u2705 Updated **{team_name}**'s {self.side} **base playbook** to `{value}`.", view=None,
        )
        await _refresh_after_scheme_edit(interaction.client)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "EditBasePlaybookView", error, "/edit_scheme_card")


class EditSchemeCardView(discord.ui.View):
    """First step: pick which part of the card to change."""

    def __init__(self, user_id: int, abbr: str, side: str):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.abbr = abbr
        self.side = side
        self.select = discord.ui.Select(
            placeholder="What do you want to change?",
            options=[discord.SelectOption(label=label[:100], value=key) for label, key, _ in EDIT_FIELDS[side]],
        )
        self.select.callback = self._on_pick
        self.add_item(self.select)

    async def _on_pick(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        key = self.select.values[0]
        label, _, choices = next(f for f in EDIT_FIELDS[self.side] if f[1] == key)
        section = (load_scheme_cards().get(self.abbr) or {}).get(self.side)
        if not section:
            await interaction.response.edit_message(content="That scheme card no longer exists.", view=None)
            return
        if key == "details":
            await interaction.response.send_modal(EditSchemeDetailsModal(self.abbr, self.side, section))
            return
        if key == "base_playbook":
            view = EditBasePlaybookView(self.user_id, self.abbr, section.get("base_playbook"), side=self.side)
            await interaction.response.edit_message(content=view.content_for(), view=view)
            return
        view = EditSchemeChoiceView(self.user_id, self.abbr, self.side, key, label, choices, section.get(key))
        await interaction.response.edit_message(content=f"Pick the new **{label.lower()}**:", view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "EditSchemeCardView", error, "/edit_scheme_card")


# ---------- /edit_install: change one part of an existing install ----------
# Same short-lived ephemeral approach as /edit_scheme_card above.

def _install_sections(side: str) -> list:
    """(label, key, kind, options, min, max) for each editable install section.
    kind is "text" (one entry per line in a popup) or "pick" (dropdown)."""
    if side == "offense":
        return [
            ("Base Formations", "formations", "text", None, 8, 15),
            ("Run Concepts", "run_concepts", "pick", CORE_RUN_CONCEPTS, 1, CORE_RUN_MAX_SELECT),
            ("Quick Pass", "quick_pass", "pick", PASS_QUICK_GAME, PASS_QUICK_MIN, PASS_QUICK_MAX),
            ("Intermediate Pass", "intermediate_pass", "pick", PASS_INTERMEDIATE, PASS_INTERMEDIATE_MIN, PASS_INTERMEDIATE_MAX),
            ("Deep Pass", "deep_pass", "pick", PASS_DEEP, PASS_DEEP_MIN, PASS_DEEP_MAX),
        ]
    from cogs.install_defense import (
        BASE_COVERAGES, BASE_COVERAGES_MAX_SELECT, PRESSURE_TYPES, PRESSURE_TYPES_MAX_SELECT,
    )
    return [
        ("Base Formations", "formations", "text", None, 1, 5),
        ("Sub Packages", "sub_packages", "text", None, 1, 8),
        ("Base Coverages", "coverages", "pick", BASE_COVERAGES, 1, BASE_COVERAGES_MAX_SELECT),
        ("Pressure Packages", "pressures", "pick", PRESSURE_TYPES, 1, PRESSURE_TYPES_MAX_SELECT),
    ]


def _load_installs(side: str) -> dict:
    if side == "offense":
        from cogs.install_offense import load_offense_installs
        return load_offense_installs()
    from cogs.install_defense import load_defense_installs
    return load_defense_installs()


def _apply_install_edit(abbr: str, side: str, key: str, value: list) -> bool:
    installs = _load_installs(side)
    install = installs.get(abbr)
    if not install:
        return False
    install[key] = value
    install["last_updated"] = datetime.now(timezone.utc).strftime("%B %d, %Y")
    installs[abbr] = install
    if side == "offense":
        from cogs.install_offense import save_offense_installs
        save_offense_installs(installs)
    else:
        from cogs.install_defense import save_defense_installs
        save_defense_installs(installs)
    return True


async def _after_install_edit(interaction: discord.Interaction):
    from cogs.scheduling import refresh_dashboard
    await refresh_dashboard(interaction.client)


def _numbered(items: list) -> str:
    return "\n".join(f"`{i + 1:02d}` {v}" for i, v in enumerate(items))


class EditInstallPickView(discord.ui.View):
    """Dropdown step for the concept/coverage/pressure sections."""

    def __init__(self, user_id: int, abbr: str, side: str, spec: tuple, current: list):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.abbr = abbr
        self.side = side
        self.label, self.key, _, options, lo, hi = spec
        current_set = set(current or [])
        self.select = discord.ui.Select(
            placeholder=f"Pick {lo}-{hi}" if lo != hi else f"Pick {lo}",
            min_values=lo,
            max_values=hi,
            options=[
                discord.SelectOption(label=lbl[:100], value=val[:100], default=val in current_set)
                for lbl, val in options
            ],
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        values = list(self.select.values)
        if not _apply_install_edit(self.abbr, self.side, self.key, values):
            await interaction.response.edit_message(content="That install no longer exists.", view=None)
            return
        team_name = load_teams().get(self.abbr, {}).get("name", self.abbr)
        await interaction.response.edit_message(
            content=f"\u2705 Updated **{team_name}**'s {self.side} **{self.label.lower()}**:\n{_numbered(values)}",
            view=None,
        )
        await _after_install_edit(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "EditInstallPickView", error, "/edit_install")


class EditInstallTextModal(discord.ui.Modal):
    """Formations / sub packages: one entry per line, pre-filled."""

    def __init__(self, abbr: str, side: str, spec: tuple, current: list):
        self.label_name, self.key, _, _, self.lo, self.hi = spec
        super().__init__(title=f"Edit {self.label_name}"[:45])
        self.abbr = abbr
        self.side = side
        self.text = discord.ui.TextInput(
            label=f"{self.label_name} (one per line, {self.lo}-{self.hi})"[:45],
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
            default="\n".join(current or [])[:1000] or None,
        )
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction):
        items = [line.strip() for line in str(self.text).splitlines() if line.strip()]
        if not (self.lo <= len(items) <= self.hi):
            await interaction.response.send_message(
                f"{self.label_name} needs {self.lo}-{self.hi} entries, you sent {len(items)}. "
                f"Run `/edit_install` again to retry.",
                ephemeral=True,
            )
            return
        too_long = [i for i in items if len(i) > 60]
        if too_long:
            await interaction.response.send_message(
                f"Each entry can be at most 60 characters. Too long: `{too_long[0][:40]}...`. "
                f"Run `/edit_install` again to retry.",
                ephemeral=True,
            )
            return
        if not _apply_install_edit(self.abbr, self.side, self.key, items):
            await interaction.response.send_message("That install no longer exists.", ephemeral=True)
            return
        team_name = load_teams().get(self.abbr, {}).get("name", self.abbr)
        await interaction.response.send_message(
            f"\u2705 Updated **{team_name}**'s {self.side} **{self.label_name.lower()}**:\n{_numbered(items)}",
            ephemeral=True,
        )
        await _after_install_edit(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _on_scheme_view_error(interaction, "EditInstallTextModal", error, "/edit_install")


class EditInstallView(discord.ui.View):
    """First step: pick which section of the install to change."""

    def __init__(self, user_id: int, abbr: str, side: str):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.abbr = abbr
        self.side = side
        self.sections = {spec[1]: spec for spec in _install_sections(side)}
        self.select = discord.ui.Select(
            placeholder="What do you want to change?",
            options=[discord.SelectOption(label=spec[0], value=spec[1]) for spec in self.sections.values()],
        )
        self.select.callback = self._on_pick
        self.add_item(self.select)

    async def _on_pick(self, interaction: discord.Interaction):
        if not await _guard_edit_user(interaction, self.user_id):
            return
        spec = self.sections[self.select.values[0]]
        install = _load_installs(self.side).get(self.abbr)
        if not install:
            await interaction.response.edit_message(content="That install no longer exists.", view=None)
            return
        current = install.get(spec[1]) or []
        if spec[2] == "text":
            await interaction.response.send_modal(
                EditInstallTextModal(self.abbr, self.side, spec, current)
            )
            return
        view = EditInstallPickView(self.user_id, self.abbr, self.side, spec, current)
        await interaction.response.edit_message(content=f"Pick the new **{spec[0].lower()}**:", view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await _on_scheme_view_error(interaction, "EditInstallView", error, "/edit_install")


class SchemeCards(commands.Cog):
    """Offense/defense scheme cards per team, set by the team's owner."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.teams = load_teams()

    def register_active_views(self):
        """Re-registers persistent ExpandSchemeCardView buttons for every team
        with a saved card, PLUS a persistent step view for every in-progress
        /set_offense_scheme or /set_defense_scheme wizard. Must be called
        once after the bot logs in, since persistent views don't survive a
        restart on their own."""
        cards = load_scheme_cards()
        for abbr, card in cards.items():
            if not card.get("offense") or not card.get("defense"):
                continue
            if abbr not in self.teams:
                continue
            view = ExpandSchemeCardView(abbr=abbr)
            self.bot.add_view(view)

        by_conference = load_teams_by_conference()
        for conf_name, conf_teams in by_conference.items():
            ready = [
                t for t in conf_teams
                if cards.get(t["abbr"].upper(), {}).get("offense") and cards.get(t["abbr"].upper(), {}).get("defense")
            ]
            if not ready:
                continue
            ready.sort(key=lambda t: t["name"])
            self.bot.add_view(SchemeCardsConferenceSelectView(conf_name, ready))

        drafts = load_scheme_card_drafts()
        for draft_key, draft in drafts.items():
            abbr, _, kind = draft_key.rpartition(":")
            if kind not in ("offense", "defense"):
                continue
            step_index = draft.get("step_index", 0)
            steps = _steps_for(kind)
            if step_index < len(steps):
                self.bot.add_view(PersistentSchemeChoiceStepView(kind, abbr, step_index))
            elif kind == "defense":
                # Defense drafts that finished the choice steps sit at the base
                # playbook step. (Older drafts never get this far, because the
                # last choice step used to save straight away.)
                self.bot.add_view(PersistentDefensePlaybookStepView(abbr))
            elif kind == "offense":
                if step_index == len(steps):
                    self.bot.add_view(PersistentBasePlaybookStepView(abbr))
                # Also covers drafts that were already at personnel before the
                # base playbook step existed (those sit at the same index).
                self.bot.add_view(PersistentPersonnelStepView(abbr))

    async def team_autocomplete(self, interaction: discord.Interaction, current: str):
        current_lower = current.lower()
        matches = [
            t for abbr, t in self.teams.items()
            if current_lower in t["name"].lower() or current_lower in abbr.lower()
        ]
        return [app_commands.Choice(name=t["name"], value=t["abbr"]) for t in matches[:25]]

    async def refresh_scheme_cards_channel(self):
        settings = load_settings()
        channel_id = settings.get("scheme_cards_channel_id")
        if not channel_id:
            return

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            return

        cards = load_scheme_cards()
        by_conference = load_teams_by_conference()
        message_ids = settings.get("scheme_cards_message_ids", {})
        updated_ids = {}

        for conf_name, conf_teams in by_conference.items():
            ready = []
            for team in conf_teams:
                abbr = team["abbr"].upper()
                card = cards.get(abbr)
                if card and card.get("offense") and card.get("defense"):
                    ready.append(team)

            if not ready:
                # No completed cards left in this conference — remove its
                # stale message (e.g. after a /clear_scheme_card leaves it empty)
                # instead of leaving an outdated image up.
                old_id = message_ids.get(conf_name)
                if old_id:
                    try:
                        old_message = await channel.fetch_message(old_id)
                        await old_message.delete()
                    except (discord.NotFound, discord.HTTPException):
                        pass
                continue

            ready.sort(key=lambda t: t["name"])
            rows = [
                {
                    "team_name": t["name"],
                    "coach_name": cards[t["abbr"].upper()].get("submitted_by"),
                    "offense_scheme": cards[t["abbr"].upper()]["offense"].get("scheme"),
                    "offense_playbook": cards[t["abbr"].upper()]["offense"].get("base_playbook"),
                    "defense_scheme": cards[t["abbr"].upper()]["defense"].get("scheme"),
                    "defense_playbook": cards[t["abbr"].upper()]["defense"].get("base_playbook"),
                    "logo_url": t.get("logoDark") or t.get("logo"),
                }
                for t in ready
            ]

            file = await build_scheme_cards_file(rows)
            embed = discord.Embed(title=conf_name, color=discord.Color.dark_grey())
            if file is not None:
                embed.set_image(url="attachment://scheme_cards.png")

            view = SchemeCardsConferenceSelectView(conf_name, ready)

            existing_id = message_ids.get(conf_name)
            message = None
            skip_this_pass = False
            if existing_id:
                try:
                    message = await channel.fetch_message(existing_id)
                except discord.NotFound:
                    message = None  # genuinely deleted -- safe to post fresh below
                except discord.HTTPException as e:
                    # Anything else (rate limited, a permissions hiccup, a network
                    # blip) is NOT proof the message is gone -- assuming so and
                    # posting a new one would create a duplicate. Skip this
                    # conference for this refresh pass instead; the next
                    # successful refresh will retry the fetch.
                    print(f"[refresh_scheme_cards_channel] Couldn't confirm {conf_name}'s message {existing_id} is gone (skipping this refresh): {e}")
                    skip_this_pass = True

            if skip_this_pass:
                continue

            if message is not None:
                edit_kwargs = {"embed": embed, "view": view}
                if file is not None:
                    edit_kwargs["attachments"] = [file]
                await message.edit(**edit_kwargs)
                updated_ids[conf_name] = message.id
            else:
                send_kwargs = {"embed": embed, "view": view, "allowed_mentions": discord.AllowedMentions.none()}
                if file is not None:
                    send_kwargs["file"] = file
                new_message = await channel.send(**send_kwargs)
                updated_ids[conf_name] = new_message.id

        settings["scheme_cards_message_ids"] = updated_ids
        save_settings(settings)

    def resolve_owned_team(self, interaction: discord.Interaction, roster: dict):
        owned = [a for a, info in roster.items() if info.get("user_id") == interaction.user.id]
        if len(owned) == 0:
            return None, "You haven't been assigned a team yet. Contact an admin to get one assigned."
        if len(owned) > 1:
            names = ", ".join(self.teams[a]["name"] for a in owned)
            return None, f"You own multiple teams ({names}) — contact an admin to sort this out."
        return owned[0], None

    # ---------- Commands ----------

    @app_commands.command(name="set_offense_scheme", description="Set your team's offensive scheme card")
    async def set_offense_scheme(self, interaction: discord.Interaction):
        roster = load_roster()
        abbr, error = self.resolve_owned_team(interaction, roster)
        if error:
            await send_ephemeral(interaction, error)
            return

        await interaction.response.send_modal(OffenseDetailsModal(cog=self, abbr=abbr))

    @app_commands.command(name="set_defense_scheme", description="Set your team's defensive scheme card")
    async def set_defense_scheme(self, interaction: discord.Interaction):
        roster = load_roster()
        abbr, error = self.resolve_owned_team(interaction, roster)
        if error:
            await send_ephemeral(interaction, error)
            return

        await interaction.response.send_modal(DefenseDetailsModal(cog=self, abbr=abbr))

    @app_commands.command(name="edit_scheme_card", description="Change part of an existing scheme card without redoing it")
    @app_commands.describe(side="Offense or defense", team="Team to edit (admin only, leave blank for your own)")
    @app_commands.choices(side=[
        app_commands.Choice(name="Offense", value="offense"),
        app_commands.Choice(name="Defense", value="defense"),
    ])
    async def edit_scheme_card(self, interaction: discord.Interaction, side: app_commands.Choice[str], team: str = None):
        if team:
            if not is_admin(interaction):
                await send_ephemeral(interaction, "Only admins can edit another team's scheme card.")
                return
            abbr, error = resolve_team(team, self.teams)
        else:
            abbr, error = self.resolve_owned_team(interaction, load_roster())
        if error:
            await send_ephemeral(interaction, error)
            return

        card = load_scheme_cards().get(abbr)
        if not card or not card.get(side.value):
            await send_ephemeral(
                interaction,
                f"**{self.teams[abbr]['name']}** doesn't have a {side.value} scheme card yet. "
                f"Use `/set_{side.value}_scheme` to create one first.",
            )
            return

        view = EditSchemeCardView(interaction.user.id, abbr, side.value)
        await interaction.response.send_message(
            f"Editing **{self.teams[abbr]['name']}**'s {side.value} card.", view=view, ephemeral=True,
        )

    @edit_scheme_card.autocomplete("team")
    async def edit_scheme_card_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="edit_install", description="Change part of an existing install without redoing it")
    @app_commands.describe(
        side="Offense or defense install",
        team="Team to edit (admin only, leave blank for your own)",
    )
    @app_commands.choices(side=[
        app_commands.Choice(name="Offense", value="offense"),
        app_commands.Choice(name="Defense", value="defense"),
    ])
    async def edit_install(self, interaction: discord.Interaction, side: app_commands.Choice[str], team: str = None):
        if team:
            if not is_admin(interaction):
                await send_ephemeral(interaction, "Only admins can edit another team's install.")
                return
            abbr, error = resolve_team(team, self.teams)
        else:
            abbr, error = self.resolve_owned_team(interaction, load_roster())
        if error:
            await send_ephemeral(interaction, error)
            return

        if not _load_installs(side.value).get(abbr):
            await send_ephemeral(
                interaction,
                f"**{self.teams[abbr]['name']}** doesn't have a {side.value} install yet. "
                f"Use `/install_{side.value}` to create one first.",
            )
            return

        view = EditInstallView(interaction.user.id, abbr, side.value)
        await interaction.response.send_message(
            f"Editing **{self.teams[abbr]['name']}**'s {side.value} install.", view=view, ephemeral=True,
        )

    @edit_install.autocomplete("team")
    async def edit_install_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="clear_scheme_card", description="Clear a team's scheme card (admin only)")
    @app_commands.describe(team="Team to clear", side="Which scheme(s) to clear")
    @app_commands.choices(side=[
        app_commands.Choice(name="Both (offense + defense)", value="both"),
        app_commands.Choice(name="Offense only", value="offense"),
        app_commands.Choice(name="Defense only", value="defense"),
    ])
    async def clear_scheme_card(self, interaction: discord.Interaction, team: str, side: app_commands.Choice[str] = None):
        if not is_admin(interaction):
            await send_ephemeral(interaction, "Only admins can clear scheme cards.")
            return

        abbr, error = resolve_team(team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return

        side_value = side.value if side else "both"

        cards = load_scheme_cards()
        card = cards.get(abbr)
        if not card or (not card.get("offense") and not card.get("defense")):
            await send_ephemeral(interaction, f"**{self.teams[abbr]['name']}** doesn't have a scheme card set.")
            return

        if side_value in ("both", "offense"):
            card.pop("offense", None)
        if side_value in ("both", "defense"):
            card.pop("defense", None)

        if not card.get("offense") and not card.get("defense"):
            cards.pop(abbr, None)
        else:
            cards[abbr] = card
        save_scheme_cards(cards)

        cleared = {"both": "offense and defense schemes", "offense": "offense scheme", "defense": "defense scheme"}[side_value]
        await send_ephemeral(interaction, f"Cleared the {cleared} for **{self.teams[abbr]['name']}**.")

        await self.refresh_scheme_cards_channel()
        from cogs.scheduling import refresh_dashboard
        await refresh_dashboard(self.bot)

    @clear_scheme_card.autocomplete("team")
    async def clear_scheme_card_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="set_team_scheme", description="Directly correct a team's offense or defense Scheme (admin only)")
    @app_commands.describe(team="Team to update", side="Offense or defense", scheme="New scheme value")
    @app_commands.choices(side=[
        app_commands.Choice(name="Offense", value="offense"),
        app_commands.Choice(name="Defense", value="defense"),
    ])
    async def set_team_scheme(self, interaction: discord.Interaction, team: str, side: app_commands.Choice[str], scheme: str):
        if not is_admin(interaction):
            await send_ephemeral(interaction, "Only admins can update a team's scheme.")
            return

        abbr, error = resolve_team(team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return

        options = OFFENSE_SCHEME_OPTIONS if side.value == "offense" else DEFENSE_SCHEME_OPTIONS
        valid_values = {value for _, value in options}
        if scheme not in valid_values:
            await send_ephemeral(
                interaction,
                f"`{scheme}` isn't a valid {side.name.lower()} scheme option. "
                f"Start typing to pick from the list.",
            )
            return

        cards = load_scheme_cards()
        card = cards.get(abbr)
        if not card or not card.get(side.value):
            await send_ephemeral(
                interaction,
                f"**{self.teams[abbr]['name']}** doesn't have a {side.name.lower()} scheme card set yet — "
                f"use `/set_{side.value}_scheme` to create one first.",
            )
            return

        card[side.value]["scheme"] = scheme
        card["last_updated"] = datetime.now(timezone.utc).strftime("%B %d, %Y")
        cards[abbr] = card
        save_scheme_cards(cards)

        await send_ephemeral(
            interaction,
            f"Updated **{self.teams[abbr]['name']}**'s {side.name.lower()} scheme to **{scheme}**.",
        )

        await self.refresh_scheme_cards_channel()
        from cogs.scheduling import refresh_dashboard
        await refresh_dashboard(self.bot)

    @set_team_scheme.autocomplete("team")
    async def set_team_scheme_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @set_team_scheme.autocomplete("scheme")
    async def set_team_scheme_scheme_autocomplete(self, interaction: discord.Interaction, current: str):
        side_value = getattr(interaction.namespace, "side", None) or "offense"
        options = OFFENSE_SCHEME_OPTIONS if side_value == "offense" else DEFENSE_SCHEME_OPTIONS
        current_lower = (current or "").lower()
        matches = [label for label, value in options if current_lower in value.lower()]
        return [app_commands.Choice(name=m, value=m) for m in matches[:25]]

    @app_commands.command(name="post_scheme_cards", description="Set this channel as the live scheme cards display (admin only)")
    async def post_scheme_cards(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await send_ephemeral(interaction, "Only admins can do that.")
            return

        # Purging the old channel and rebuilding every conference's image
        # can easily exceed Discord's 3-second interaction window, so defer
        # immediately rather than risking "Unknown interaction" (10062) on a
        # slow purge -- that's what was crashing this command.
        await interaction.response.defer(ephemeral=True)

        settings = load_settings()
        old_channel_id = settings.get("scheme_cards_channel_id")

        # Always purge whatever's currently posted in the old channel --
        # whether that's the old per-team embeds, a previous image table, or
        # stray messages -- so this command guarantees a clean rebuild
        # rather than depending on message IDs having been tracked correctly.
        if old_channel_id:
            old_channel = self.bot.get_channel(old_channel_id)
            if old_channel is not None:
                await old_channel.purge(limit=300, check=lambda m: m.author == self.bot.user)

        settings["scheme_cards_channel_id"] = interaction.channel_id
        settings["scheme_cards_message_ids"] = {}
        save_settings(settings)

        await self.refresh_scheme_cards_channel()
        await send_ephemeral_followup(interaction, "This channel is now the live scheme cards display.")

    @app_commands.command(name="view_scheme_card", description="View a team's scheme card")
    @app_commands.describe(team="Team to view")
    async def view_scheme_card(self, interaction: discord.Interaction, team: str):
        abbr, error = resolve_team(team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return

        cards = load_scheme_cards()
        card = cards.get(abbr)
        if not card or (not card.get("offense") and not card.get("defense")):
            await send_ephemeral(interaction, f"No scheme card set yet for **{self.teams[abbr]['name']}**.")
            return

        embed = build_scheme_card_embed(self.teams[abbr], card)
        await interaction.response.send_message(embed=embed)

    @view_scheme_card.autocomplete("team")
    async def view_scheme_card_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="view_archived_scheme_card", description="View a team's scheme card from a past dynasty year")
    @app_commands.describe(year="Which archived dynasty year to look in", team="Team to view")
    async def view_archived_scheme_card(self, interaction: discord.Interaction, year: str, team: str):
        abbr, error = resolve_team(team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return

        cards = load_archived_scheme_cards(year)
        card = cards.get(abbr)
        if not card or (not card.get("offense") and not card.get("defense")):
            await send_ephemeral(interaction, f"No archived scheme card found for **{self.teams[abbr]['name']}** in {year}.")
            return

        embed = build_scheme_card_embed(self.teams[abbr], card)
        embed.set_footer(text=f"Archived from {year}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @view_archived_scheme_card.autocomplete("year")
    async def view_archived_scheme_card_year_autocomplete(self, interaction: discord.Interaction, current: str):
        years = list_archived_scheme_card_years()
        current_lower = current.lower()
        return [
            app_commands.Choice(name=y, value=y)
            for y in years if current_lower in y.lower()
        ][:25]

    @view_archived_scheme_card.autocomplete("team")
    async def view_archived_scheme_card_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="copy_scheme_card", description="Copy a scheme card from one team onto another (admin only)")
    @app_commands.describe(
        from_team="Team whose scheme card to copy",
        to_team="Team to attach it to",
        from_year="Optional: pull from an archived dynasty year instead of the current live card",
    )
    async def copy_scheme_card(self, interaction: discord.Interaction, from_team: str, to_team: str, from_year: str = None):
        if not is_admin(interaction):
            await send_ephemeral(interaction, "Only admins can copy scheme cards between teams.")
            return

        from_abbr, error = resolve_team(from_team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return
        to_abbr, error = resolve_team(to_team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return
        if from_abbr == to_abbr:
            await send_ephemeral(interaction, "Source and destination are the same team.")
            return

        if from_year:
            source_cards = load_archived_scheme_cards(from_year)
            source_label = f"{self.teams[from_abbr]['name']} ({from_year})"
        else:
            source_cards = load_scheme_cards()
            source_label = self.teams[from_abbr]['name']

        card = source_cards.get(from_abbr)
        if not card or (not card.get("offense") and not card.get("defense")):
            await send_ephemeral(interaction, f"No scheme card found for **{source_label}**.")
            return

        cards = load_scheme_cards()
        existing = cards.get(to_abbr)
        overwrite_note = ""
        if existing and (existing.get("offense") or existing.get("defense")):
            overwrite_note = f" (overwrote **{self.teams[to_abbr]['name']}**'s existing card)"

        # Copy, not reference -- to_abbr's card should be free to diverge from
        # the source afterward without mutating whatever it was copied from.
        cards[to_abbr] = json.loads(json.dumps(card))
        save_scheme_cards(cards)

        await send_ephemeral(interaction, f"✅ Copied **{source_label}**'s scheme card onto **{self.teams[to_abbr]['name']}**{overwrite_note}.")
        await self.refresh_scheme_cards_channel()

    @copy_scheme_card.autocomplete("from_team")
    async def copy_scheme_card_from_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @copy_scheme_card.autocomplete("to_team")
    async def copy_scheme_card_to_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @copy_scheme_card.autocomplete("from_year")
    async def copy_scheme_card_from_year_autocomplete(self, interaction: discord.Interaction, current: str):
        years = list_archived_scheme_card_years()
        current_lower = current.lower()
        return [
            app_commands.Choice(name=y, value=y)
            for y in years if current_lower in y.lower()
        ][:25]

    @app_commands.command(name="view_offense_install", description="View a team's offensive install")
    @app_commands.describe(team="Team to view")
    async def view_offense_install(self, interaction: discord.Interaction, team: str):
        abbr, error = resolve_team(team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return

        from cogs.install_offense import load_offense_installs
        installs = load_offense_installs()
        install = installs.get(abbr)
        if not install:
            await send_ephemeral(interaction, f"No offensive install submitted yet for **{self.teams[abbr]['name']}**.")
            return

        embed = _build_offense_install_embed(self.teams[abbr], install)
        await interaction.response.send_message(embed=embed)

    @view_offense_install.autocomplete("team")
    async def view_offense_install_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="view_defense_install", description="View a team's defensive install")
    @app_commands.describe(team="Team to view")
    async def view_defense_install(self, interaction: discord.Interaction, team: str):
        abbr, error = resolve_team(team, self.teams)
        if error:
            await send_ephemeral(interaction, error)
            return

        from cogs.install_defense import load_defense_installs
        installs = load_defense_installs()
        install = installs.get(abbr)
        if not install:
            await send_ephemeral(interaction, f"No defensive install submitted yet for **{self.teams[abbr]['name']}**.")
            return

        embed = _build_defense_install_embed(self.teams[abbr], install)
        await interaction.response.send_message(embed=embed)

    @view_defense_install.autocomplete("team")
    async def view_defense_install_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(
        name="missing_scheme_cards",
        description="List rostered teams missing an offense and/or defense scheme card (admin only)",
    )
    async def missing_scheme_cards(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await send_ephemeral(interaction, "Only admins can do that.")
            return

        roster = load_roster()
        if not roster:
            await send_ephemeral(interaction, "No teams are currently rostered.")
            return

        cards = load_scheme_cards()

        incomplete = []  # (team_name, username, missing_label)
        for abbr, entry in roster.items():
            if abbr not in self.teams:
                continue
            card = cards.get(abbr, {})
            has_offense = bool(card.get("offense") and card["offense"].get("scheme"))
            has_defense = bool(card.get("defense") and card["defense"].get("scheme"))

            if has_offense and has_defense:
                continue

            if not has_offense and not has_defense:
                missing = "Offense + Defense"
            elif not has_offense:
                missing = "Offense"
            else:
                missing = "Defense"

            team_name = self.teams[abbr]["name"]
            username = entry.get("username", "Unknown")
            incomplete.append((team_name, username, missing))

        if not incomplete:
            embed = discord.Embed(
                title="✅ All Scheme Cards Complete",
                description="Every rostered team has both an offense and defense scheme card set.",
                color=discord.Color.green(),
            )
            embed.set_footer(text="This message will disappear in 5 minutes.")
            await send_ephemeral(interaction, embed=embed, delete_after=300)
            return

        incomplete.sort(key=lambda x: x[0])
        lines = []
        for team_name, username, missing in incomplete:
            lines.append(f"`{team_name}`\n{username} — *missing {missing}*")

        embed = discord.Embed(
            title=f"Missing Scheme Cards ({len(incomplete)})",
            description="\n\n".join(lines),
            color=discord.Color.orange(),
        )
        embed.set_footer(text="This message will disappear in 5 minutes.")

        await send_ephemeral(interaction, embed=embed, delete_after=300)


    @app_commands.command(
        name="missing_installs",
        description="List rostered teams missing an offense and/or defense install (admin only)",
    )
    async def missing_installs(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await send_ephemeral(interaction, "Only admins can do that.")
            return

        roster = load_roster()
        if not roster:
            await send_ephemeral(interaction, "No teams are currently rostered.")
            return

        from cogs.install_offense import load_offense_installs
        from cogs.install_defense import load_defense_installs
        offense_installs = load_offense_installs()
        defense_installs = load_defense_installs()

        incomplete = []  # (team_name, username, missing_label)
        for abbr, entry in roster.items():
            if abbr not in self.teams:
                continue
            has_offense = abbr in offense_installs
            has_defense = abbr in defense_installs

            if has_offense and has_defense:
                continue

            if not has_offense and not has_defense:
                missing = "Offense + Defense"
            elif not has_offense:
                missing = "Offense"
            else:
                missing = "Defense"

            team_name = self.teams[abbr]["name"]
            username = entry.get("username", "Unknown")
            incomplete.append((team_name, username, missing))

        if not incomplete:
            embed = discord.Embed(
                title="✅ All Installs Complete",
                description="Every rostered team has both an offense and defense install submitted.",
                color=discord.Color.green(),
            )
            embed.set_footer(text="This message will disappear in 5 minutes.")
            await send_ephemeral(interaction, embed=embed, delete_after=300)
            return

        incomplete.sort(key=lambda x: x[0])
        lines = []
        for team_name, username, missing in incomplete:
            lines.append(f"`{team_name}`\n{username} — *missing {missing}*")

        embed = discord.Embed(
            title=f"Missing Installs ({len(incomplete)})",
            description="\n\n".join(lines),
            color=discord.Color.orange(),
        )
        embed.set_footer(text="This message will disappear in 5 minutes.")

        await send_ephemeral(interaction, embed=embed, delete_after=300)


async def setup(bot: commands.Bot):
    await bot.add_cog(SchemeCards(bot))
