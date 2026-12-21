import os
import re
import tempfile
from datetime import datetime, timedelta
import gradio as gr
import pandas as pd
from ktem.app import BasePage
from ktem.authz import get_access_context, has_upload_access
from ktem.db.models import Conversation, Settings, Team, User, UserAccess, engine
from ktem.mail_utils import send_gap_report
from theflow.settings import settings as flowsettings
from sqlalchemy import inspect, text
from sqlmodel import Session, select


def _resolve_user_names(session: Session) -> dict[str, str]:
    users = session.exec(select(User)).all()
    return {u.id: u.username for u in users}


def _resolve_team_names(session: Session) -> dict[str, str]:
    teams = session.exec(select(Team)).all()
    return {t.id: t.name for t in teams}


def _resolve_group_names(session: Session) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Map group IDs to group names, and team IDs to their groups.

    Returns (group_id→name, team_id→set[group_id]).
    """
    name_map: dict[str, str] = {}
    team_group_map: dict[str, set[str]] = {}
    team_id_to_name = {t.id: t.name for t in session.exec(select(Team)).all()}
    inspector = inspect(session.connection())
    for tname in inspector.get_table_names():
        if "__group" in tname and "index__" in tname:
            try:
                rows = session.exec(
                    text(f'SELECT id, name, data FROM "{tname}"')
                ).all()
                for (gid, name, data) in rows:
                    name_map[str(gid)] = name
                    if data:
                        import json
                        try:
                            d = json.loads(data) if isinstance(data, str) else data
                            team_ids = d.get("team_ids", [])
                            for tid in team_ids:
                                tid_str = str(tid)
                                if tid_str not in team_group_map:
                                    team_group_map[tid_str] = set()
                                team_group_map[tid_str].add(str(gid))
                        except (json.JSONDecodeError, TypeError):
                            pass
            except Exception:
                continue
    return name_map, team_group_map


def _visible_user_ids(session: Session, actor) -> set[str]:
    if not actor:
        return set()
    if actor.is_admin:
        return {actor.user.id}
    if actor.is_key_user:
        stmt = select(UserAccess).where(UserAccess.created_by == actor.user.id)
        created_users = {row.user_id for row in session.exec(stmt).all()}
        created_users.add(actor.user.id)
        return created_users
    return {actor.user.id}


def _all_user_ids(session: Session) -> set[str]:
    users = session.exec(select(User)).all()
    return {u.id for u in users}


def _scope_label(actor) -> str:
    if not actor:
        return "Keine Daten"
    if actor.is_admin:
        return "Gesamt-Übersicht (Admin)"
    if actor.is_key_user:
        return "Team-Übersicht (Key-User)"
    return "Meine Daten"


def _parse_sources_from_html(html: str) -> list[str]:
    if not html:
        return []
    sources = re.findall(r'data-src="[^"]*file=([^"]+)"', html)
    seen = set()
    names = []
    for src in sources:
        name = src.rsplit("/", 1)[-1] if "/" in src else src
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _message_pair(messages, index):
    if not isinstance(index, int) or index < 0 or index >= len(messages):
        return "", ""
    item = messages[index]
    if isinstance(item, dict):
        return item.get("content", ""), ""
    if isinstance(item, (list, tuple)):
        user_msg = item[0] if len(item) >= 1 else ""
        bot_msg = item[1] if len(item) >= 2 else ""
        return user_msg or "", bot_msg or ""
    return str(item), ""


def _like_entry_parts(entry):
    if isinstance(entry, dict):
        raw_index = entry.get("index", entry.get("idx", 0))
        message = entry.get("value", entry.get("message", ""))
        liked = entry.get("liked", entry.get("like", False))
    elif isinstance(entry, (list, tuple)) and len(entry) >= 3:
        raw_index, message, liked = entry[0], entry[1], entry[2]
    else:
        return None

    if isinstance(raw_index, (list, tuple)):
        raw_index = raw_index[0] if raw_index else 0
    try:
        index = int(raw_index)
    except (TypeError, ValueError):
        index = 0
    return index, message, bool(liked)


NO_HIT_PATTERNS = [
    "Keine Treffer",
    "No evidence",
    "nicht in den bereitgestellten Kontexten",
    "nicht direkt enthalten",
    "nicht enthalten",
    "keine relevanten Informationen",
    "Es tut mir leid",
    "kann ich Ihnen keine Informationen",
    "liegen mir keine Informationen",
    "keine passenden Informationen",
    "nicht genug Informationen",
    "kann ich dazu leider keine Auskunft",
    "weiß ich nicht",
    "keine Informationen gefunden",
]


def _is_no_hit(bot_text: str) -> bool:
    if not bot_text:
        return False
    t = str(bot_text).lower()
    return any(p.lower() in t for p in NO_HIT_PATTERNS)


def _extract_selected_data(data_source: dict) -> dict:
    """Extract team+group info from data_source.selected for all index entries."""
    if not data_source:
        return {}
    selected = data_source.get("selected", {})
    if not isinstance(selected, dict):
        return {}
    result = {}
    for index_key, index_data in selected.items():
        team_filter = ""
        group_filter = []
        if isinstance(index_data, list):
            if len(index_data) > 3:
                team_filter = str(index_data[3] or "").strip()
            if len(index_data) > 4:
                group_filter = _extract_group_ids(index_data[4])
        result[str(index_key)] = {
            "team_filter": team_filter,
            "group_filter": group_filter,
        }
    return result


def _extract_group_ids(value) -> list[str]:
    """Extract group IDs from any possible format.

    Der group_selector kann sein:
    - dict: {"group_id": "...", "files": [...]}
    - str:  '{"group_id": "...", "files": [...]}'
    - list: [{"group_id": "...", "files": [...]}]
    - None
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        ids = []
        for item in value:
            ids.extend(_extract_group_ids(item))
        return ids
    if isinstance(value, dict):
        gid = value.get("group_id", "")
        return [str(gid)] if gid else []
    if isinstance(value, str) and value.strip():
        try:
            import json as _json
            parsed = _json.loads(value)
            return _extract_group_ids(parsed)
        except (_json.JSONDecodeError, TypeError):
            pass
    return []


class StatisticsPage(BasePage):

    def __init__(self, app):
        self._app = app
        self.on_building_ui()

    def on_building_ui(self):
        # ── Wissenslücken (immer offen) ──
        with gr.Accordion("Wissenslücken", open=True):
            with gr.Row():
                self.gap_days = gr.Dropdown(
                    label="Zeitraum",
                    choices=[("Letzte 7 Tage", 7), ("Letzte 30 Tage", 30), ("Alle", 0)],
                    value=30,
                    interactive=True,
                    scale=3,
                )
                self.btn_refresh = gr.Button("Aktualisieren", variant="primary", scale=1)
            self.gap_table = gr.DataFrame(
                headers=["Team", "Dateigruppe", "Frage", "Vorgeschlagenes Dokument", "Datum"],
                interactive=False,
                label="Fragen ohne Antwort",
            )

        # ── Chat-Statistik (zu) ──
        with gr.Accordion("Chat-Statistik", open=False):
            with gr.Row():
                self.total_questions = gr.Number(label="Fragen gestellt", value=0, interactive=False)
                self.citation_hit_rate = gr.Number(label="Trefferquote (%)", value=0, interactive=False)
                self.total_convs_count = gr.Number(label="Chats geführt", value=0, interactive=False)

        # ── Dokument-Nutzung (zu) ──
        with gr.Accordion("Dokument-Nutzung", open=False):
            with gr.Row():
                self.top_docs = gr.DataFrame(
                    headers=["Dokument", "Team", "Zitiert in Chats"],
                    interactive=False,
                    label="Meistzitierte Dokumente",
                )
                self.unused_docs = gr.DataFrame(
                    headers=["Dokument", "Team"],
                    interactive=False,
                    label="Ungenutzte Dokumente",
                )

        # ── Bewertungen (zu) ──
        with gr.Accordion("Bewertungen", open=False):
            with gr.Row():
                self.total_likes = gr.Number(label="👍 Positiv", value=0, interactive=False)
                self.total_dislikes = gr.Number(label="👎 Negativ", value=0, interactive=False)
                self.like_quote = gr.Number(label="Quote (%)", value=0, interactive=False)
                self.feedback_count = gr.Number(label="Chats bewertet", value=0, interactive=False)
            self.recent_negative = gr.DataFrame(
                headers=["Benutzer", "Frage", "Antwort (Vorschau)", "Quellen"],
                interactive=False,
                label="Zuletzt negativ bewertet",
            )

        # ── Nutzer-Aktivität (zu) ──
        with gr.Accordion("Nutzer-Aktivität", open=False, visible=False) as self.user_activity_section:
            self.user_activity_table = gr.DataFrame(
                headers=["Benutzer", "Fragen", "👍", "👎", "Letzte Aktivität"],
                interactive=False,
                label="Nutzer-Aktivität",
            )

        # ── Wissenslücken zurücksetzen ──
        with gr.Accordion("Wissenslücken zurücksetzen", open=False, visible=False) as self.reset_section:
            with gr.Row():
                self.reset_team = gr.Dropdown(
                    label="Team zurücksetzen",
                    choices=[("Alle Teams", "__all__")],
                    value="__all__",
                    interactive=True,
                    scale=2,
                )
                self.reset_group = gr.Dropdown(
                    label="Dateigruppe zurücksetzen",
                    choices=[("Alle Gruppen", "__all__")],
                    value="__all__",
                    interactive=True,
                    scale=2,
                )
                self.btn_reset = gr.Button(
                    "Zurücksetzen", variant="stop", scale=1,
                )

        # ── Export ──
        with gr.Accordion("Export", open=False, visible=False) as self.filter_section:
            with gr.Row():
                self.filter_team = gr.Dropdown(
                    label="Team filtern",
                    choices=[],
                    value=None,
                    interactive=True,
                )
                self.filter_user = gr.Dropdown(
                    label="Nutzer filtern",
                    choices=[],
                    value=None,
                    interactive=True,
                )
            with gr.Row():
                self.gap_csv_btn = gr.DownloadButton(
                    "CSV herunterladen", variant="primary", visible=False,
                    elem_classes=["csv-download-btn"]
                )

        # ── Mail-Versand (nur Admin) ──
        with gr.Accordion("Mail-Versand", open=False, visible=False) as self.mail_section:
            with gr.Row():
                self.mail_user = gr.Dropdown(
                    label="Benutzer",
                    choices=[("Alle Benutzer", "__all__")],
                    value="__all__",
                    interactive=True,
                    scale=1,
                )
                self.mail_team = gr.Dropdown(
                    label="Team",
                    choices=[("Alle Teams", "__all__")],
                    value="__all__",
                    interactive=True,
                    scale=1,
                )
                self.mail_group = gr.Dropdown(
                    label="Dateigruppe",
                    choices=[("Alle Gruppen", "__all__")],
                    value="__all__",
                    interactive=True,
                    scale=1,
                )
            @gr.render(inputs=[self.mail_user, self.mail_team, self.mail_group])
            def _render_mail_recipients(mail_user, mail_team, mail_group):
                recipients = self._get_mail_recipient_list(mail_user, mail_team, mail_group)
                if not recipients:
                    gr.Markdown("_Keine Empfänger mit hinterlegter E-Mail-Adresse gefunden._")
                    return
                # Spaltenkopf
                with gr.Row(equal_height=True):
                    gr.Markdown("**Benutzer**", scale=2)
                    gr.Markdown("**E-Mail**", scale=3)
                    gr.Markdown("**Team**", scale=2)
                    gr.Markdown("**Gruppe**", scale=3)
                    gr.Markdown("", scale=1)
                    gr.Markdown("", scale=1)
                for r in recipients:
                    with gr.Row(equal_height=True):
                        gr.Textbox(value=r['Benutzer'], interactive=False, show_label=False, container=False, scale=2)
                        gr.Textbox(value=r['E-Mail'], interactive=False, show_label=False, container=False, scale=3)
                        gr.Textbox(value=r['Team'], interactive=False, show_label=False, container=False, scale=2)
                        gr.Textbox(value=r['Dateigruppe'], interactive=False, show_label=False, container=False, scale=3)
                        test_btn = gr.Button("Test", variant="secondary", size="sm", min_width=1, scale=1)
                        send_btn = gr.Button("Senden", variant="primary", size="sm", min_width=1, scale=1)
                        # Closure captures the email for this row
                        test_btn.click(
                            fn=lambda email=r["E-Mail"]: self._send_test_to_one(email),
                            inputs=[], outputs=[],
                        )
                        send_btn.click(
                            fn=lambda email=r["E-Mail"]: self._send_report_to_one(email),
                            inputs=[], outputs=[],
                        )

    def on_register_events(self):
        all_outputs = [
            self.gap_days,
            self.gap_csv_btn,
            self.gap_table,
            self.total_questions,
            self.citation_hit_rate,
            self.total_convs_count,
            self.top_docs,
            self.unused_docs,
            self.total_likes,
            self.total_dislikes,
            self.like_quote,
            self.feedback_count,
            self.recent_negative,
            self.user_activity_section,
            self.user_activity_table,
            self.filter_team,
            self.filter_user,
            self.filter_section,
            self.reset_team,
            self.reset_group,
            self.btn_reset,
            self.reset_section,
            self.mail_section,
            self.mail_user,
            self.mail_team,
            self.mail_group,
        ]

        self.btn_refresh.click(
            self.load_statistics,
            inputs=[self._app.user_id, self.filter_team, self.filter_user, self.gap_days],
            outputs=all_outputs,
        )

        self._app.user_id.change(
            self.load_statistics,
            inputs=[self._app.user_id, self.filter_team, self.filter_user, self.gap_days],
            outputs=all_outputs,
        )

        self.filter_team.change(
            self.load_statistics,
            inputs=[self._app.user_id, self.filter_team, self.filter_user, self.gap_days],
            outputs=all_outputs,
        )

        self.filter_user.change(
            self.load_statistics,
            inputs=[self._app.user_id, self.filter_team, self.filter_user, self.gap_days],
            outputs=all_outputs,
        )

        self.reset_team.change(
            self._update_reset_groups,
            inputs=[self._app.user_id, self.reset_team],
            outputs=[self.reset_group],
        )

        self.mail_user.change(
            self._update_mail_teams,
            inputs=[self._app.user_id, self.mail_user],
            outputs=[self.mail_team, self.mail_group],
        )
        self.mail_team.change(
            self._update_mail_users,
            inputs=[self._app.user_id, self.mail_team],
            outputs=[self.mail_user],
        ).then(
            self._update_mail_groups,
            inputs=[self._app.user_id, self.mail_user, self.mail_team],
            outputs=[self.mail_group],
        )

        self.btn_reset.click(
            self.do_reset,
            inputs=[self._app.user_id, self.reset_team, self.reset_group],
            outputs=[],
        ).then(
            self.load_statistics,
            inputs=[self._app.user_id, self.filter_team, self.filter_user, self.gap_days],
            outputs=all_outputs,
        )

    def load_statistics(self, user_id=None, filter_team=None, filter_user=None, gap_days=None):
        with Session(engine) as session:
            actor = get_access_context(session, user_id)
            if not actor:
                return self._empty_result()

            visible_ids = _visible_user_ids(session, actor)
            names = _resolve_user_names(session)
            team_names = _resolve_team_names(session)
            group_names, team_group_map = _resolve_group_names(session)

            # ── Dropdown-Choices ──
            if actor.is_admin:
                all_teams = session.exec(select(Team)).all()
                team_choices = [(t.name, t.id) for t in all_teams]
            elif actor.is_key_user:
                all_teams = session.exec(select(Team)).all()
                team_choices = [(t.name, t.id) for t in all_teams
                                if getattr(t, "owner_user_id", None) == actor.user.id]
            else:
                team_choices = []

            user_choices = []
            for u in session.exec(select(User)).all():
                if u.id in visible_ids:
                    user_choices.append((u.username, u.id))

            is_privileged = actor.is_admin or actor.is_key_user
            is_admin = bool(actor.is_admin)
            team_visible = is_privileged and len(team_choices) > 0
            user_visible = is_privileged

            # ── Effektive User-IDs ──
            if filter_team and is_privileged:
                stmt = select(UserAccess).where(UserAccess.team_id.like(f"%{filter_team}%"))
                team_user_ids = {row.user_id for row in session.exec(stmt).all()}
                effective_ids = (visible_ids & team_user_ids) if visible_ids else team_user_ids
            else:
                effective_ids = visible_ids

            if filter_user and filter_user in effective_ids:
                effective_ids = {filter_user}

            # Globale IDs für aggregierte Zahlen (Admin)
            global_ids = _all_user_ids(session) if actor.is_admin else effective_ids

            # ── Daten laden ──
            all_convs = []
            for uid in global_ids:
                all_convs.extend(session.exec(
                    select(Conversation).where(Conversation.user == uid)
                ).all())

            existing_sources = self._get_existing_source_names(session)
            source_team_map = self._build_source_team_map(session)

            doc_citation_counts = {}
            total_questions = 0
            questions_with_hits = 0
            questions_without_hits = 0
            total_convs = 0
            user_activity = {}
            all_negative = []
            total_likes = 0
            total_dislikes = 0
            feedback_conv_count = 0
            gap_rows = []

            # Datumsfilter
            cutoff = None
            if gap_days and gap_days > 0:
                cutoff = datetime.utcnow() - timedelta(days=gap_days)

            # Reset-Zeitstempel laden
            reset_timestamps = self._load_reset_timestamps(str(user_id)) if user_id else {}

            for c in all_convs:
                ds = c.data_source or {}
                messages = ds.get("messages", [])
                likes_data = ds.get("likes", [])
                retrieval_msgs = ds.get("retrieval_messages", [])

                conv_date = None
                if hasattr(c, "date_updated") and c.date_updated:
                    conv_date = c.date_updated
                elif hasattr(c, "date_created") and c.date_created:
                    conv_date = c.date_created
                if conv_date and cutoff and conv_date.replace(tzinfo=None) < cutoff:
                    continue

                user_msgs = []
                for idx in range(len(messages)):
                    user_msg, _ = _message_pair(messages, idx)
                    if user_msg:
                        user_msgs.append((idx, user_msg))
                q_count = len(user_msgs)
                total_questions += q_count

                uid = c.user
                visible_detail = uid in effective_ids

                if visible_detail:
                    if uid not in user_activity:
                        user_activity[uid] = {"questions": 0, "likes": 0, "dislikes": 0, "last_active": ""}
                    user_activity[uid]["questions"] += q_count
                    date_str = str(conv_date)[:16] if conv_date else ""
                    if date_str > user_activity[uid]["last_active"]:
                        user_activity[uid]["last_active"] = date_str

                # Team+Gruppe aus selected extrahieren
                selected_info = _extract_selected_data(ds)

                for r_idx, retrieval_html in enumerate(retrieval_msgs):
                    html = str(retrieval_html) if retrieval_html else ""
                    # Prüfe auch die Bot-Antwort (z.B. "nicht in den Kontexten")
                    # messages ist eine Liste von [Frage, Antwort]-Paaren
                    bot_answer = ""
                    if r_idx < len(messages):
                        _, bot_answer = _message_pair(messages, r_idx)
                    is_no_hit = (
                        "Keine Treffer" in html
                        or "No evidence" in html
                        or _is_no_hit(bot_answer)
                    )
                    is_hit = "pdf-link" in html or "citation" in html

                    if is_no_hit:
                        questions_without_hits += 1
                    elif is_hit:
                        questions_with_hits += 1
                        if visible_detail:
                            for s in _parse_sources_from_html(html):
                                if s in existing_sources:
                                    doc_citation_counts[s] = doc_citation_counts.get(s, 0) + 1

                    # Wissenslücken: Keine Treffer sammeln
                    if is_no_hit:
                        user_msg_text = ""
                        for mi, mtext in user_msgs:
                            if mi == r_idx:
                                user_msg_text = mtext
                                break

                        teams = []
                        groups = []
                        for _ik, sd in selected_info.items():
                            tf = sd.get("team_filter", "")
                            gf = sd.get("group_filter", [])
                            if tf:
                                teams.append(team_names.get(tf, tf))
                            if gf:
                                for g in gf:
                                    gid = str(g)
                                    groups.append(group_names.get(gid, gid))

                        # Ziel-Dokument: verfügbares PDF oder Namensvorschlag
                        target_doc = "-"
                        available_docs = _parse_sources_from_html(html)
                        if available_docs:
                            target_doc = available_docs[0]
                        elif user_msg_text:
                            words = user_msg_text.lower().split()
                            punct = "?!.,:;\"'"
                            keywords = [w.strip(punct) for w in words
                                        if len(w.strip(punct)) > 3][:3]
                            if keywords:
                                target_doc = "_".join(keywords) + ".pdf"
                        datum_str_ls = "-"
                        if conv_date:
                            try:
                                datum_str_ls = conv_date.strftime("%d.%m.%Y %H:%M")
                            except (AttributeError, ValueError):
                                datum_str_ls = str(conv_date)[:16]
                        gap_rows.append({
                            "Team": ", ".join(teams) if teams else "-",
                            "Dateigruppe": ", ".join(groups) if groups else "-",
                            "Frage": user_msg_text[:200] if user_msg_text else "-",
                            "Fehlendes Dokument": target_doc,
                            "Datum": datum_str_ls,
                        })

                if messages:
                    total_convs += 1

                if likes_data:
                    feedback_conv_count += 1
                for entry in likes_data:
                    like_parts = _like_entry_parts(entry)
                    if like_parts:
                        idx, msg, liked = like_parts
                        if liked:
                            total_likes += 1
                            if visible_detail:
                                user_activity[uid]["likes"] += 1
                        else:
                            total_dislikes += 1
                            if visible_detail:
                                user_activity[uid]["dislikes"] += 1
                                bot_msg = ""
                                _, bot_msg_value = _message_pair(messages, idx)
                                if bot_msg_value:
                                    bot_msg = str(bot_msg_value)
                                sources = []
                                if idx < len(retrieval_msgs) and retrieval_msgs[idx]:
                                    sources = _parse_sources_from_html(str(retrieval_msgs[idx]))
                                filtered_srcs = [s for s in sources if s in existing_sources]
                                all_negative.append({
                                    "Benutzer": names.get(uid, uid),
                                    "Frage": (str(msg) if msg else "")[:80],
                                    "Antwort (Vorschau)": bot_msg[:100] if bot_msg else "-",
                                    "Quellen": ", ".join(filtered_srcs[:3]) if filtered_srcs else "-",
                                })

            # ── Berechnungen ──
            total_all = total_likes + total_dislikes
            like_quote_val = round(100 * total_likes / total_all, 1) if total_all else 0
            total_hits = questions_with_hits + questions_without_hits
            hit_rate = round(100 * questions_with_hits / total_hits, 1) if total_hits else 0

            def _df_empty(cols, placeholder="-"):
                return pd.DataFrame([{c: placeholder for c in cols}])

            # Haeufigkeit: gleiche Frage mit gleichem Team+Gruppe zaehlen
            from collections import Counter
            key_counts_ls = Counter((r["Team"], r["Dateigruppe"], r["Frage"]) for r in gap_rows)
            for r in gap_rows:
                r["Haeufigkeit"] = key_counts_ls[(r["Team"], r["Dateigruppe"], r["Frage"])]

            # Wissensluecken-Tabelle: Reset-Filter anwenden
            if reset_timestamps:
                filtered_gap_rows = []
                for row in gap_rows:
                    row_teams = [t.strip() for t in row["Team"].split(",") if t.strip() != "-"]
                    row_groups = [g.strip() for g in row["Dateigruppe"].split(",") if g.strip() != "-"]
                    row_date = row.get("Datum", "")
                    visible = True
                    # Konvertiere row_date zu datetime für genauen Vergleich
                    row_dt = None
                    if row_date and row_date != "-":
                        # Datum im deutschen Format (DD.MM.YYYY HH:MM) oder ISO
                        for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                            try:
                                row_dt = datetime.strptime(row_date[:len(fmt)], fmt)
                                break
                            except (ValueError, TypeError):
                                continue
                        if row_dt is None:
                            try:
                                row_dt = datetime.fromisoformat(row_date)
                            except (ValueError, TypeError):
                                pass
                    for scope_key, reset_dt in reset_timestamps.items():
                        try:
                            reset_dt_parsed = datetime.fromisoformat(reset_dt)
                        except (ValueError, TypeError):
                            continue
                        if row_dt and row_dt > reset_dt_parsed:
                            continue
                        if scope_key == "__all__":
                            visible = False
                            break
                        if scope_key == "__none__":
                            if (not row_teams or row_teams == ["-"]) and (not row_groups or row_groups == ["-"]):
                                visible = False
                                break
                            continue
                        if scope_key in row_teams or scope_key in row_groups:
                            visible = False
                            break
                    if visible:
                        filtered_gap_rows.append(row)
                gap_rows = filtered_gap_rows

            gap_rows.sort(key=lambda r: r["Datum"], reverse=True)
            gap_df = pd.DataFrame(gap_rows) if gap_rows else _df_empty(
                ["Team", "Dateigruppe", "Frage", "Fehlendes Dokument", "Datum", "Haeufigkeit"]
            )

            # CSV-Download (nur Admin) — nach Team/User filtern
            csv_visible = is_admin
            csv_path = None
            if csv_visible and gap_rows:
                csv_rows = gap_rows
                # Nach gewähltem Team filtern (Spalte "Team")
                if filter_team:
                    filter_team_name = None
                    for t in team_choices:
                        if t[1] == filter_team:
                            filter_team_name = t[0]
                            break
                    if filter_team_name:
                        csv_rows = [
                            r for r in csv_rows
                            if filter_team_name in (r.get("Team", "") or "")
                        ]
                if csv_rows:
                    datum = datetime.utcnow().strftime("%Y-%m-%d")
                    csv_path = os.path.join(
                        tempfile.gettempdir(),
                        f"Wissensluecken_{datum}.csv",
                    )
                    pd.DataFrame(csv_rows).to_csv(csv_path, index=False, sep=";", encoding="utf-8-sig")

            neg_rows = sorted(all_negative, key=lambda r: r["Benutzer"])[:20]
            neg_df = pd.DataFrame(neg_rows) if neg_rows else _df_empty(
                ["Benutzer", "Frage", "Antwort (Vorschau)", "Quellen"]
            )

            filtered_citations = {k: v for k, v in doc_citation_counts.items() if k in existing_sources}
            top_docs_sorted = sorted(filtered_citations.items(), key=lambda x: -x[1])[:15]
            top_rows = []
            for d, c in top_docs_sorted:
                top_rows.append({
                    "Dokument": d,
                    "Team": source_team_map.get(d, "-"),
                    "Zitiert in Chats": c,
                })
            top_df = pd.DataFrame(top_rows) if top_rows else _df_empty(
                ["Dokument", "Team", "Zitiert in Chats"], "Keine Daten"
            )

            unused_docs_set = set(existing_sources) - set(doc_citation_counts.keys())
            unused_rows = []
            for n in sorted(unused_docs_set)[:30]:
                unused_rows.append({
                    "Dokument": n,
                    "Team": source_team_map.get(n, "-"),
                })
            unused_df = pd.DataFrame(unused_rows) if unused_rows else _df_empty(
                ["Dokument", "Team"], "Keine ungenutzten Dokumente"
            )

            ua_rows = []
            for uid, stats in sorted(user_activity.items(), key=lambda x: -x[1]["questions"]):
                ua_rows.append({
                    "Benutzer": names.get(uid, uid),
                    "Fragen": stats["questions"],
                    "👍": stats["likes"],
                    "👎": stats["dislikes"],
                    "Letzte Aktivität": stats["last_active"],
                })
            ua_df = pd.DataFrame(ua_rows) if ua_rows else _df_empty(
                ["Benutzer", "Fragen", "👍", "👎", "Letzte Aktivität"]
            )

            show_ua = is_privileged
            # Mail-Settings laden
            mail_settings = self._load_mail_settings(str(user_id)) if user_id else {}
            # Gradio DownloadButton: bei leerem CSV ein Dummy verwenden
            return (
                gr.update(value=gap_days if gap_days else 30),
                gr.update(value=csv_path, visible=csv_visible),
                gap_df,
                total_questions,
                hit_rate,
                total_convs,
                top_df,
                unused_df,
                total_likes,
                total_dislikes,
                like_quote_val,
                feedback_conv_count,
                neg_df,
                gr.update(visible=show_ua),
                gr.update(visible=show_ua, value=ua_df),
                gr.update(choices=team_choices, visible=team_visible),
                gr.update(choices=user_choices, visible=user_visible),
                gr.update(visible=is_privileged),
                gr.update(choices=self._build_reset_team_choices(team_names, is_admin, actor=actor), value="__all__", visible=is_privileged),
                gr.update(choices=self._build_reset_group_choices(group_names, team_group_map, is_admin, filter_team, actor=actor), value="__all__", visible=is_privileged),
                gr.update(visible=is_privileged),
                gr.update(visible=is_privileged),
                gr.update(visible=is_privileged),
                gr.update(choices=self._build_mail_user_choices(session, names, is_admin, actor=actor), value="__all__", visible=is_privileged),
                gr.update(choices=[("Alle Teams", "__all__")], value="__all__", visible=is_privileged),
                gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__", visible=is_privileged),
            )

    def _load_reset_timestamps(self, user_id: str) -> dict[str, str]:
        """Lädt die Reset-Zeitstempel aus der Settings-Tabelle."""
        with Session(engine) as s:
            row = s.exec(select(Settings).where(Settings.user == str(user_id))).first()
            if row and row.setting:
                return row.setting.get("stats_reset", {})
        return {}

    def _save_reset_timestamp(self, user_id: str, scope_key: str):
        """Speichert einen Reset-Zeitstempel für einen Bereich."""
        now = datetime.utcnow().isoformat()
        with Session(engine) as s:
            row = s.exec(select(Settings).where(Settings.user == str(user_id))).first()
            if row:
                stg = dict(row.setting or {})
                resets = dict(stg.get("stats_reset", {}))
                resets[scope_key] = now
                stg["stats_reset"] = resets
                row.setting = stg
                s.add(row)
            # Kein Settings-Eintrag vorhanden → nichts tun (wird beim ersten
            # Einstellungen-Besuch automatisch mit Defaults angelegt)
            s.commit()

    def _update_reset_groups(self, user_id, team_filter):
        if not user_id:
            return gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")
        with Session(engine) as session:
            actor = get_access_context(session, user_id)
            if not actor or not (actor.is_admin or actor.is_key_user):
                return gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")
            group_names, team_group_map = _resolve_group_names(session)
            is_admin = bool(actor.is_admin)
            # Convert team name to ID for team_group_map lookup
            team_id = None
            if team_filter and team_filter != "__all__":
                teams = session.exec(select(Team).where(Team.name == team_filter)).all()
                if teams:
                    team_id = teams[0].id
        return gr.update(
            choices=self._build_reset_group_choices(
                group_names, team_group_map, is_admin, team_id or team_filter, actor=actor
            ),
            value="__all__",
        )

    def do_reset(self, user_id, reset_team, reset_group):
        if not user_id:
            return
        scope = []
        if reset_team and reset_team != "__all__":
            scope.append(reset_team)
        if reset_group and reset_group != "__all__":
            scope.append(reset_group)
        if not scope:
            scope.append("__all__")
        for key in scope:
            self._save_reset_timestamp(str(user_id), key)
        gr.Info("Bereich zurückgesetzt. Neue Lücken werden ab jetzt erfasst.")

    def _build_reset_team_choices(self, team_names, is_admin, actor=None):
        choices = [("Alle Teams", "__all__"), ("Ohne Team-Zuordnung", "__none__")]
        # Keyuser: nur eigene Teams
        if actor and actor.is_key_user and not is_admin:
            for tid, tname in sorted(team_names.items(), key=lambda x: x[1]):
                if tid in (actor.team_ids or []):
                    choices.append((tname, tname))
            return choices
        if not is_admin:
            return choices
        for tid, tname in sorted(team_names.items(), key=lambda x: x[1]):
            choices.append((tname, tname))
        return choices

    def _build_reset_group_choices(self, group_names, team_group_map, is_admin, team_filter="", actor=None):
        choices = [("Alle Gruppen", "__all__"), ("Ohne Gruppen-Zuordnung", "__none__")]
        # Keyuser: nur Gruppen aus eigenen Teams
        if actor and actor.is_key_user and not is_admin:
            allowed = set()
            for tid, group_ids in team_group_map.items():
                if tid in (actor.team_ids or []):
                    allowed.update(group_ids)
            items = [(gid, gname) for gid, gname in group_names.items() if gid in allowed]
            for gid, gname in sorted(items, key=lambda x: x[1]):
                choices.append((gname, gname))
            return choices
        if not is_admin:
            return choices
        if team_filter and team_filter != "__all__":
            # team_filter can be team UUID or team name
            allowed = set()
            for team_id, group_ids in team_group_map.items():
                if team_id == team_filter:
                    allowed.update(group_ids)
            if not allowed:
                # Try matching by team name via group data
                pass  # Fall through to empty
            items = [(gid, gname) for gid, gname in group_names.items() if gid in allowed]
        else:
            items = list(group_names.items())
        for gid, gname in sorted(items, key=lambda x: x[1]):
            choices.append((gname, gname))
        return choices

    def _get_existing_source_names(self, session) -> set[str]:
        inspector = inspect(session.connection())
        sources = set()
        for tname in inspector.get_table_names():
            if tname.startswith("index__") and tname.endswith("__source"):
                try:
                    rows = session.exec(text(f'SELECT name FROM "{tname}"')).all()
                    for (name,) in rows:
                        sources.add(name)
                except Exception:
                    continue
        return sources

    def _build_source_team_map(self, session) -> dict[str, str]:
        """Erstellt ein Mapping Dokument-Name -> Team-Name."""
        mapping = {}
        teams = session.exec(select(Team)).all()
        team_id_to_name = {t.id: t.name for t in teams}
        inspector = inspect(session.connection())
        for tname in inspector.get_table_names():
            if tname.startswith("index__") and tname.endswith("__source"):
                try:
                    rows = session.exec(text(f'SELECT name, note FROM "{tname}"')).all()
                    for (name, note) in rows:
                        if note:
                            import json
                            try:
                                note_data = json.loads(note) if isinstance(note, str) else note
                                team_ids = note_data.get("team_ids", [])
                                if team_ids:
                                    team_names = []
                                    for tid in team_ids:
                                        tn = team_id_to_name.get(str(tid), str(tid))
                                        team_names.append(tn)
                                    mapping[name] = ", ".join(team_names)
                            except (json.JSONDecodeError, TypeError):
                                pass
                except Exception:
                    continue
        return mapping

    def _load_mail_settings(self, user_id: str) -> dict:
        """Lädt die Mail-Einstellungen aus der Settings-Tabelle."""
        with Session(engine) as s:
            row = s.exec(select(Settings).where(Settings.user == str(user_id))).first()
            if row and row.setting:
                return row.setting.get("mail_gaps", {})
        return {}

    def _save_mail_settings(self, user_id: str, recipient: str, interval: str):
        """Speichert die Mail-Einstellungen."""
        with Session(engine) as s:
            row = s.exec(select(Settings).where(Settings.user == str(user_id))).first()
            if row:
                stg = dict(row.setting or {})
                stg["mail_gaps"] = {"recipient": recipient, "interval": interval}
                row.setting = stg
                s.add(row)
                s.commit()

    def _resolve_mail_recipients(self, session, user_filter: str, team_filter: str, group_filter: str) -> list[str]:
        """Ermittelt die E-Mail-Empfänger basierend auf Benutzer-/Team-/Gruppen-Auswahl."""
        recipients = []
        users = session.exec(select(User)).all()
        group_names, team_group_map = _resolve_group_names(session)
        for u in users:
            # Benutzer-Filter
            if user_filter and user_filter != "__all__":
                if u.id != user_filter:
                    continue
            # E-Mail aus Settings laden
            stmt = select(Settings).where(Settings.user == u.id)
            settings_row = session.exec(stmt).first()
            user_email = ""
            if settings_row and settings_row.setting:
                user_email = settings_row.setting.get("user_email", "").strip()
            if not user_email:
                continue
            # Prüfe Team-Zugehörigkeit
            if team_filter and team_filter != "__all__":
                ua = session.exec(
                    select(UserAccess).where(UserAccess.user_id == u.id)
                ).first()
                if not ua or team_filter not in (ua.team_id or ""):
                    continue
            # Prüfe Gruppen-Zugehörigkeit
            if group_filter and group_filter != "__all__":
                user_groups = self._get_user_groups(session, u.id, group_names, team_group_map)
                if group_filter not in user_groups:
                    continue
            if user_email not in recipients:
                recipients.append(user_email)
        return recipients

    def _get_user_teams(self, session, user_id: str) -> list[str]:
        """Ermittelt die Teams eines Benutzers."""
        ua = session.exec(select(UserAccess).where(UserAccess.user_id == user_id)).first()
        if not ua or not ua.team_id:
            return []
        return [tid for tid in ua.team_id.split("|") if tid]

    def _get_user_groups(self, session, user_id: str, group_names: dict, team_group_map: dict) -> set[str]:
        """Ermittelt die Gruppen eines Benutzers via Conversations."""
        convs = session.exec(select(Conversation).where(Conversation.user == user_id)).all()
        user_groups = set()
        for c in convs:
            ds = c.data_source or {}
            selected_info = _extract_selected_data(ds)
            for sd in selected_info.values():
                gf = sd.get("group_filter", [])
                for g in gf:
                    gname = group_names.get(str(g), str(g))
                    user_groups.add(gname)
        return user_groups

    def _update_mail_users(self, user_id, team_filter):
        """Kaskadiert: Team → Benutzer."""
        if not user_id:
            return gr.update(choices=[("Alle Benutzer", "__all__")], value="__all__")
        with Session(engine) as session:
            actor = get_access_context(session, user_id)
            if not actor or not (actor.is_admin or actor.is_key_user):
                return gr.update(choices=[("Alle Benutzer", "__all__")], value="__all__")
            names = _resolve_user_names(session)
            is_admin = bool(actor.is_admin)
            return gr.update(
                choices=self._build_mail_user_choices(session, names, is_admin, team_filter or "", actor=actor),
                value="__all__",
            )

    def _update_mail_teams(self, user_id, mail_user):
        """Kaskadiert: Benutzer → Teams → Gruppen."""
        if not user_id:
            return gr.update(choices=[("Alle Teams", "__all__")], value="__all__"), gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")
        with Session(engine) as session:
            actor = get_access_context(session, user_id)
            if not actor or not (actor.is_admin or actor.is_key_user):
                return gr.update(choices=[("Alle Teams", "__all__")], value="__all__"), gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")
            team_names = _resolve_team_names(session)
            # Keyuser: nur eigene Teams
            if actor.is_key_user and not actor.is_admin:
                allowed_team_ids = set(actor.team_ids)
            else:
                allowed_team_ids = set(team_names.keys())
            if mail_user and mail_user != "__all__":
                user_team_ids = self._get_user_teams(session, mail_user)
                team_choices = [("Alle Teams", "__all__")]
                for tid in user_team_ids:
                    if tid in allowed_team_ids:
                        tname = team_names.get(tid, tid)
                        team_choices.append((tname, tname))
            else:
                team_choices = [("Alle Teams", "__all__")]
                for tid, tname in sorted(team_names.items(), key=lambda x: x[1]):
                    if tid in allowed_team_ids:
                        team_choices.append((tname, tname))
        return gr.update(choices=team_choices, value="__all__"), gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")

    def _update_mail_groups(self, user_id, mail_user, team_filter):
        """Kaskadiert: Team → Gruppen (mit Benutzer-Filter)."""
        if not user_id:
            return gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")
        with Session(engine) as session:
            actor = get_access_context(session, user_id)
            if not actor or not (actor.is_admin or actor.is_key_user):
                return gr.update(choices=[("Alle Gruppen", "__all__")], value="__all__")
            group_names, team_group_map = _resolve_group_names(session)
            team_id = None
            if team_filter and team_filter != "__all__":
                teams = session.exec(select(Team).where(Team.name == team_filter)).all()
                if teams:
                    team_id = teams[0].id
            choices = [("Alle Gruppen", "__all__")]
            if team_id:
                allowed = set()
                for tid, group_ids in team_group_map.items():
                    if tid == team_id:
                        allowed.update(group_ids)
                items = [(gid, gname) for gid, gname in group_names.items() if gid in allowed]
            else:
                items = list(group_names.items())
            # Wenn Benutzer ausgewählt, nur dessen Gruppen zeigen
            if mail_user and mail_user != "__all__":
                user_groups = self._get_user_groups(session, mail_user, group_names, team_group_map)
                items = [(gid, gname) for gid, gname in items if gname in user_groups]
            for gid, gname in sorted(items, key=lambda x: x[1]):
                choices.append((gname, gname))
        return gr.update(choices=choices, value="__all__")

    def _build_mail_user_choices(self, session, names: dict, is_admin: bool, team_filter: str = "", actor=None) -> list:
        """Baut die Benutzer-Auswahl: alle Benutzer, optional nach Team gefiltert."""
        choices = [("Alle Benutzer", "__all__")]
        if actor is None:
            return choices
        if not is_admin and not (actor and actor.is_key_user):
            return choices
        # Keyuser: nur Benutzer aus eigenen Teams
        allowed_team_ids = set()
        if actor.is_key_user and not actor.is_admin:
            allowed_team_ids = set(actor.team_ids)
        users = session.exec(select(User)).all()
        for u in sorted(users, key=lambda x: x.username.lower()):
            # Keyuser-Filter: nur Benutzer aus den eigenen Teams
            if allowed_team_ids and not actor.is_admin:
                ua = session.exec(select(UserAccess).where(UserAccess.user_id == u.id)).first()
                if not ua or not ua.team_id:
                    continue
                user_team_ids = set(ua.team_id.split("|"))
                if not allowed_team_ids.intersection(user_team_ids):
                    continue
            # Team-Filter
            if team_filter and team_filter != "__all__":
                ua = session.exec(select(UserAccess).where(UserAccess.user_id == u.id)).first()
                if not ua or team_filter not in (ua.team_id or ""):
                    continue
            choices.append((u.username, u.id))
        return choices

    def _build_mail_recipient_rows(self, session, user_filter: str, team_filter: str, group_filter: str) -> pd.DataFrame:
        """Baut die Empfänger-Tabelle: Benutzer → Team → Gruppe → E-Mail."""
        rows = []
        team_names = _resolve_team_names(session)
        group_names, team_group_map = _resolve_group_names(session)
        users = session.exec(select(User)).all()
        for u in users:
            # Benutzer-Filter
            if user_filter and user_filter != "__all__":
                if u.id != user_filter:
                    continue
            # E-Mail aus Settings
            stmt = select(Settings).where(Settings.user == u.id)
            settings_row = session.exec(stmt).first()
            user_email = ""
            if settings_row and settings_row.setting:
                user_email = settings_row.setting.get("user_email", "").strip()
            if not user_email:
                continue
            # Team ermitteln
            ua = session.exec(select(UserAccess).where(UserAccess.user_id == u.id)).first()
            team_label = "-"
            user_team_ids = []
            if ua and ua.team_id:
                user_team_ids = ua.team_id.split("|") if isinstance(ua.team_id, str) else [ua.team_id]
                team_labels = [team_names.get(tid, tid) for tid in user_team_ids if tid]
                team_label = ", ".join(team_labels) if team_labels else "-"
            # Team-Filter
            if team_filter and team_filter != "__all__":
                if team_filter not in user_team_ids:
                    continue
            # Gruppen ermitteln
            user_groups = self._get_user_groups(session, u.id, group_names, team_group_map)
            group_label = ", ".join(sorted(user_groups)) if user_groups else "-"
            # Gruppen-Filter
            if group_filter and group_filter != "__all__":
                if group_filter not in user_groups:
                    continue
            rows.append({
                "Benutzer": u.username,
                "Team": team_label,
                "Dateigruppe": group_label,
                "E-Mail": user_email,
            })
        if not rows:
            return pd.DataFrame([{"Benutzer": "-", "Team": "-", "Dateigruppe": "-", "E-Mail": "Keine Empfänger mit E-Mail"}])
        rows.sort(key=lambda r: r["Benutzer"])
        return pd.DataFrame(rows)

    def _get_mail_recipient_list(self, mail_user, mail_team, mail_group) -> list[dict]:
        """Liefert Liste von Empfaenger-Dicts fuer die UI (ohne DB-Session overhead)."""
        with Session(engine) as session:
            return self._build_mail_recipient_dicts(session, mail_user or "__all__", mail_team or "__all__", mail_group or "__all__")

    def _build_mail_recipient_dicts(self, session, user_filter: str, team_filter: str, group_filter: str) -> list[dict]:
        """Baut Empfaenger-Liste mit (Benutzer, Team, Gruppe, E-Mail)."""
        rows = []
        team_names = _resolve_team_names(session)
        group_names, team_group_map = _resolve_group_names(session)
        users = session.exec(select(User)).all()
        for u in users:
            if user_filter and user_filter != "__all__":
                if u.id != user_filter:
                    continue
            stmt = select(Settings).where(Settings.user == u.id)
            settings_row = session.exec(stmt).first()
            user_email = ""
            if settings_row and settings_row.setting:
                user_email = settings_row.setting.get("user_email", "").strip()
            if not user_email:
                continue
            ua = session.exec(select(UserAccess).where(UserAccess.user_id == u.id)).first()
            team_label = "-"
            user_team_ids = []
            if ua and ua.team_id:
                user_team_ids = ua.team_id.split("|") if isinstance(ua.team_id, str) else [ua.team_id]
                team_labels = [team_names.get(tid, tid) for tid in user_team_ids if tid]
                team_label = ", ".join(team_labels) if team_labels else "-"
            if team_filter and team_filter != "__all__":
                if team_filter not in user_team_ids:
                    continue
            user_groups = self._get_user_groups(session, u.id, group_names, team_group_map)
            group_label = ", ".join(sorted(user_groups)) if user_groups else "-"
            if group_filter and group_filter != "__all__":
                if group_filter not in user_groups:
                    continue
            rows.append({
                "Benutzer": u.username,
                "Team": team_label,
                "Dateigruppe": group_label,
                "E-Mail": user_email,
            })
        if not rows:
            return []
        rows.sort(key=lambda r: r["Benutzer"])
        return rows

    def _send_test_to_one(self, email: str):
        """Sendet eine Test-Mail an einen einzelnen Empfaenger."""
        try:
            smtp_host = getattr(flowsettings, "KH_SMTP_HOST", "")
            if not smtp_host:
                gr.Warning("SMTP nicht konfiguriert.")
                return
            smtp_port = int(getattr(flowsettings, "KH_SMTP_PORT", "587"))
            smtp_user = getattr(flowsettings, "KH_SMTP_USER", "")
            smtp_pass = getattr(flowsettings, "KH_SMTP_PASSWORD", "")
            smtp_sender = getattr(flowsettings, "KH_SMTP_SENDER", smtp_user)
            send_gap_report(
                smtp_host=smtp_host, smtp_port=smtp_port,
                smtp_user=smtp_user, smtp_password=smtp_pass,
                sender=smtp_sender, recipient=email,
                csv_path=None,
            )
            gr.Info(f"Test-Mail an {email} gesendet.")
        except Exception as e:
            gr.Warning(f"Fehler beim Senden: {e}")

    def _send_report_to_one(self, email: str):
        """Sendet den Wissensluecken-Report an einen einzelnen Empfaenger."""
        smtp_host = getattr(flowsettings, "KH_SMTP_HOST", "")
        if not smtp_host:
            gr.Warning("SMTP nicht konfiguriert.")
            return
        smtp_port = int(getattr(flowsettings, "KH_SMTP_PORT", "587"))
        smtp_user = getattr(flowsettings, "KH_SMTP_USER", "")
        smtp_pass = getattr(flowsettings, "KH_SMTP_PASSWORD", "")
        smtp_sender = getattr(flowsettings, "KH_SMTP_SENDER", smtp_user)
        with Session(engine) as session:
            recipient_info = self._resolve_recipient_info(session, [email])
            if not recipient_info:
                gr.Warning(f"Keine Benutzerdaten fuer {email}.")
                return
            team_names = _resolve_team_names(session)
            group_names, team_group_map = _resolve_group_names(session)
            all_gap_rows = self._collect_all_gaps(session, team_names, group_names)
        if not all_gap_rows:
            gr.Info("Keine Wissensluecken vorhanden.")
            return
        info = recipient_info.get(email, {})
        allowed_teams = info.get("teams", set())
        allowed_groups = info.get("groups", set())
        filtered = [
            row for row in all_gap_rows
            if self._row_visible_for_recipient(row, allowed_teams, allowed_groups)
        ]
        if not filtered:
            gr.Info(f"Keine Wissensluecken fuer {email}.")
            return
        try:
            csv_path = os.path.join(tempfile.gettempdir(), f"Wissensluecken_{email}.csv")
            pd.DataFrame(filtered).to_csv(csv_path, index=False, sep=";", encoding="utf-8-sig")
            group_parts = list(sorted(allowed_teams)) + list(sorted(allowed_groups))
            group_info = ", ".join(group_parts[:3]) if group_parts else ""
            send_gap_report(
                smtp_host=smtp_host, smtp_port=smtp_port,
                smtp_user=smtp_user, smtp_password=smtp_pass,
                sender=smtp_sender, recipient=email,
                csv_path=csv_path,
                gap_count=len(filtered),
                group_info=group_info,
            )
            gr.Info(f"Report an {email} gesendet ({len(filtered)} Luecken).")
        except Exception as e:
            gr.Warning(f"Fehler beim Senden: {e}")

    def _refresh_mail_recipients(self, user_id, mail_user, mail_team, mail_group):
        """Aktualisiert die Empfänger-Tabelle."""
        if not user_id:
            return pd.DataFrame([{"Benutzer": "-", "Team": "-", "Dateigruppe": "-", "E-Mail": "-"}])
        with Session(engine) as session:
            return self._build_mail_recipient_rows(session, mail_user, mail_team, mail_group)

    def _on_recipient_selected(self, table, ev: gr.SelectData):
        """Merk dir die ausgewählte E-Mail aus der Empfänger-Tabelle."""
        if ev.index and ev.index[0] < len(table):
            row = table.iloc[ev.index[0]].to_dict()
            return row.get("E-Mail", "").strip()
        return None

    def _resolve_recipient_info(self, session, recipients: list[str]) -> dict:
        """Ermittelt Teams und Gruppen fuer jeden E-Mail-Empfaenger."""
        info = {}
        group_names, team_group_map = _resolve_group_names(session)
        team_names = _resolve_team_names(session)
        users = session.exec(select(User)).all()
        email_to_user = {}
        for u in users:
            stmt = select(Settings).where(Settings.user == u.id)
            row = session.exec(stmt).first()
            if row and row.setting:
                em = row.setting.get("user_email", "").strip()
                if em:
                    email_to_user[em] = u.id
        for email in recipients:
            uid = email_to_user.get(email)
            if not uid:
                continue
            # Explizite Mail-Teams/-Gruppen aus Settings laden
            stmt = select(Settings).where(Settings.user == uid)
            settings_row = session.exec(stmt).first()
            explicit_teams = []
            explicit_groups = []
            if settings_row and settings_row.setting:
                explicit_teams = settings_row.setting.get("mail_teams", [])
                explicit_groups = settings_row.setting.get("mail_groups", [])
            # Teams: explizite Liste oder automatisch aus UserAccess
            if explicit_teams:
                user_teams = set()
                for tid in explicit_teams:
                    tname = team_names.get(tid, tid)
                    if tname:
                        user_teams.add(tname)
            else:
                user_teams = set()
                ua = session.exec(select(UserAccess).where(UserAccess.user_id == uid)).first()
                if ua and ua.team_id:
                    for tid in ua.team_id.split("|"):
                        tname = team_names.get(tid, tid)
                        if tname:
                            user_teams.add(tname)
            # Gruppen: explizite Liste oder automatisch aus Conversations
            if explicit_groups:
                user_groups = set(explicit_groups)
            else:
                user_groups = self._get_user_groups(session, uid, group_names, team_group_map)
            info[email] = {"teams": user_teams, "groups": user_groups}
        return info

    def _collect_all_gaps(self, session, team_names: dict, group_names: dict) -> list[dict]:
        """Sammelt ALLE Wissensluecken (fuer nachtraegliche Filterung)."""
        global_ids = _all_user_ids(session)
        all_convs = []
        for uid in global_ids:
            all_convs.extend(session.exec(
                select(Conversation).where(Conversation.user == uid)
            ).all())
        rows = []
        for c in all_convs:
            ds = c.data_source or {}
            messages = ds.get("messages", [])
            retrieval_msgs = ds.get("retrieval_messages", [])
            conv_date = getattr(c, "date_updated", None) or getattr(c, "date_created", None)
            selected_info = _extract_selected_data(ds)
            for r_idx, retrieval_html in enumerate(retrieval_msgs):
                html = str(retrieval_html) if retrieval_html else ""
                user_msg_text = ""
                bot_answer = ""
                if r_idx < len(messages):
                    user_msg_text, bot_answer = _message_pair(messages, r_idx)
                is_no_hit = (
                    "Keine Treffer" in html
                    or "No evidence" in html
                    or _is_no_hit(bot_answer)
                )
                if not is_no_hit:
                    continue
                teams = []
                groups = []
                for _ik, sd in selected_info.items():
                    tf = sd.get("team_filter", "")
                    gf = sd.get("group_filter", [])
                    if tf:
                        teams.append(team_names.get(tf, tf))
                    if gf:
                        for g in gf:
                            groups.append(group_names.get(str(g), str(g)))
                target_doc = "-"
                available_docs = _parse_sources_from_html(html)
                if available_docs:
                    target_doc = available_docs[0]
                elif user_msg_text:
                    words = user_msg_text.lower().split()
                    punct = "?!.,:;\"'"
                    keywords = [w.strip(punct) for w in words if len(w.strip(punct)) > 3][:3]
                    if keywords:
                        target_doc = "_".join(keywords) + ".pdf"
                datum_str = "-"
                if conv_date:
                    try:
                        datum_str = conv_date.strftime("%d.%m.%Y")
                    except (AttributeError, ValueError):
                        datum_str = str(conv_date)[:10]
                rows.append({
                    "Team": ", ".join(teams) if teams else "-",
                    "Dateigruppe": ", ".join(groups) if groups else "-",
                    "Frage": user_msg_text[:200] if user_msg_text else "-",
                    "Fehlendes Dokument": target_doc,
                    "Datum": datum_str,
                })
        # Haeufigkeit: gleiche Frage mit gleichem Team+Gruppe zaehlen
        from collections import Counter
        key_counts = Counter((r["Team"], r["Dateigruppe"], r["Frage"]) for r in rows)
        for r in rows:
            r["Haeufigkeit"] = key_counts[(r["Team"], r["Dateigruppe"], r["Frage"])]
        return rows

    def _row_visible_for_recipient(self, row: dict, allowed_teams: set, allowed_groups: set) -> bool:
        """Prueft ob eine Wissensluecken-Zeile fuer den Empfaenger sichtbar ist."""
        row_teams = set(t.strip() for t in row.get("Team", "").split(",") if t.strip() and t.strip() != "-")
        row_groups = set(g.strip() for g in row.get("Dateigruppe", "").split(",") if g.strip() and g.strip() != "-")
        # Wenn Empfaenger weder Teams noch Gruppen hat: keine Luecken sichtbar
        if not allowed_teams and not allowed_groups:
            return False
        # Zeilen ohne Team/Gruppe: nur zeigen wenn Empfaenger keine Teams UND Gruppen hat
        if not row_teams and not row_groups:
            return False
        # Check ob eine Team-Uebereinstimmung existiert
        if row_teams & allowed_teams:
            return True
        if row_groups & allowed_groups:
            return True
        return False

    def send_mail_test(self, user_id, mail_user, mail_team, mail_group, mail_selected_email=None):
        """Sendet eine Test-Mail an den ausgewählten Empfänger."""
        if not user_id:
            gr.Warning("Nicht eingeloggt.")
            return
        smtp_host = getattr(flowsettings, "KH_SMTP_HOST", "")
        smtp_port = int(getattr(flowsettings, "KH_SMTP_PORT", "587"))
        smtp_user = getattr(flowsettings, "KH_SMTP_USER", "")
        smtp_pass = getattr(flowsettings, "KH_SMTP_PASSWORD", "")
        smtp_sender = getattr(flowsettings, "KH_SMTP_SENDER", smtp_user)
        if not smtp_host or not smtp_user or not smtp_pass:
            gr.Warning("SMTP nicht konfiguriert (KH_SMTP_HOST, _USER, _PASSWORD in .env).")
            return
        # Wurde in der Tabelle ein Empfänger angeklickt?
        if mail_selected_email and mail_selected_email != "-":
            test_recipient = mail_selected_email
        else:
            with Session(engine) as session:
                recipients = self._resolve_mail_recipients(session, mail_user, mail_team, mail_group)
            if not recipients:
                gr.Warning("Keine Empfänger mit hinterlegter E-Mail-Adresse gefunden. E-Mails können in der Benutzerverwaltung hinterlegt werden.")
                return
            test_recipient = recipients[0]
        try:
            send_gap_report(
                smtp_host=smtp_host, smtp_port=smtp_port,
                smtp_user=smtp_user, smtp_password=smtp_pass,
                sender=smtp_sender, recipient=test_recipient,
                csv_path=None,
            )
            gr.Info(f"Test-Mail an {test_recipient} gesendet.")
        except Exception as e:
            gr.Warning(f"Fehler beim Senden: {e}")

    def send_mail_now(self, user_id, mail_user, mail_team, mail_group, mail_selected_email=None):
        """Sendet den aktuellen Wissensluecken-Report per Mail (gefiltert nach Empfaenger-Rechten)."""
        if not user_id:
            gr.Warning("Nicht eingeloggt.")
            return
        smtp_host = getattr(flowsettings, "KH_SMTP_HOST", "")
        smtp_port = int(getattr(flowsettings, "KH_SMTP_PORT", "587"))
        smtp_user = getattr(flowsettings, "KH_SMTP_USER", "")
        smtp_pass = getattr(flowsettings, "KH_SMTP_PASSWORD", "")
        smtp_sender = getattr(flowsettings, "KH_SMTP_SENDER", smtp_user)
        if not smtp_host or not smtp_user or not smtp_pass:
            gr.Warning("SMTP nicht konfiguriert (KH_SMTP_HOST, _USER, _PASSWORD in .env).")
            return
        with Session(engine) as session:
            actor = get_access_context(session, user_id)
            if not actor or not (actor.is_admin or actor.is_key_user):
                gr.Warning("Nur fuer Admin und Keyuser.")
                return
            if mail_selected_email and mail_selected_email != "-":
                recipients = [mail_selected_email]
            else:
                recipients = self._resolve_mail_recipients(session, mail_user, mail_team, mail_group)
            if not recipients:
                gr.Warning("Keine Empfaenger mit hinterlegter E-Mail-Adresse gefunden.")
                return
            # Empfaenger-Map: E-Mail -> (user_id, teams, groups)
            recipient_info = self._resolve_recipient_info(session, recipients)
            if not recipient_info:
                gr.Warning("Keine Empfaenger mit hinterlegter E-Mail-Adresse gefunden.")
                return
            # Report bauen (gefiltert pro Empfaenger)
            team_names = _resolve_team_names(session)
            group_names, team_group_map = _resolve_group_names(session)
            all_gap_rows = self._collect_all_gaps(session, team_names, group_names)
        if not all_gap_rows:
            gr.Info("Keine Wissensluecken vorhanden.")
            return
        try:
            sent = 0
            for email, info in recipient_info.items():
                allowed_teams = info.get("teams", set())
                allowed_groups = info.get("groups", set())
                # Filtere Zeilen nach den Rechten des Empfaengers
                filtered = [
                    row for row in all_gap_rows
                    if self._row_visible_for_recipient(row, allowed_teams, allowed_groups)
                ]
                if not filtered:
                    continue
                # Temp-CSV pro Empfaenger
                csv_path = os.path.join(tempfile.gettempdir(), f"Wissensluecken_mail_{sent}.csv")
                pd.DataFrame(filtered).to_csv(csv_path, index=False, sep=";", encoding="utf-8-sig")
                # Gruppen/Team-Info für Betreff und Body
                group_parts = []
                if allowed_teams:
                    group_parts.extend(sorted(allowed_teams))
                if allowed_groups:
                    group_parts.extend(sorted(allowed_groups))
                group_info = ", ".join(group_parts[:3]) if group_parts else ""
                send_gap_report(
                    smtp_host=smtp_host, smtp_port=smtp_port,
                    smtp_user=smtp_user, smtp_password=smtp_pass,
                    sender=smtp_sender, recipient=email,
                    csv_path=csv_path,
                    gap_count=len(filtered),
                    group_info=group_info,
                )
                sent += 1
            if sent > 0:
                gr.Info(f"Report an {sent} Empfaenger gesendet.")
            else:
                gr.Info("Keine Wissensluecken fuer die ausgewaehlten Empfaenger.")
        except Exception as e:
            gr.Warning(f"Fehler beim Senden: {e}")

    def _empty_result(self):
        return (
            gr.update(value=30),
            gr.update(visible=False),
            pd.DataFrame([{"Team": "-", "Dateigruppe": "-",
                           "Frage": "-", "Datum": "-", "Fehlendes Dokument": "-"}]),
            0, 0, 0,
            pd.DataFrame([{"Dokument": "-", "Team": "-", "Zitiert in Chats": "-"}]),
            pd.DataFrame([{"Dokument": "-", "Team": "-"}]),
            0, 0, 0, 0,
            pd.DataFrame([{"Benutzer": "-", "Frage": "-", "Antwort (Vorschau)": "-", "Quellen": "-"}]),
            gr.update(visible=False),
            gr.update(visible=False),
            gr.update(choices=[], visible=False),
            gr.update(choices=[], visible=False),
            gr.update(visible=False),
            gr.update(choices=[("Alle Teams", "__all__"), ("Ohne Team-Zuordnung", "__none__")], visible=False),
            gr.update(choices=[("Alle Gruppen", "__all__"), ("Ohne Gruppen-Zuordnung", "__none__")], visible=False),
            gr.update(visible=False),
            gr.update(visible=False),
            gr.update(choices=[("Alle Benutzer", "__all__")], visible=False),
            gr.update(choices=[("Alle Teams", "__all__")], visible=False),
            gr.update(choices=[("Alle Gruppen", "__all__")], visible=False),
        )
