"""Interface Streamlit — Extracteur de factures IAM YAZAKI.
Auto-routing : N° Client → Usine → Départements → Budget.
"""

from __future__ import annotations

import io
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

# ─── Config de page (DOIT être le 1er appel Streamlit) ───────────────────────
st.set_page_config(
    page_title="YAZAKI · Factures IAM",
    page_icon="🟥",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ─── Imports internes ─────────────────────────────────────────────────────────
from config import load_config, safe_filename, fmt_money, DATA_DIR, ROOT_DIR
from ui_components import apply_custom_css, init_session_state, render_info_card
from excel_export import contracts_to_excel
from invoice_utils import contracts_dataframe, save_invoice_record, load_ocr_engine
from invoice_parser import parse_invoice
from budget_tracker import BudgetTracker
from budget_models import DuplicateInvoiceError, ValidationError, BudgetProcessingError
import database as db

# ─── Init ─────────────────────────────────────────────────────────────────────
init_session_state()
apply_custom_css()
db.init_db()

CONFIG_PATH = ROOT_DIR / "config.json"

# ─── Budget Tracker Init ──────────────────────────────────────────────────────
budget_tracker = BudgetTracker()
budget_tracker.init_departments(load_config())


# ══════════════════════════════════════════════════════════════════════════════
# Helpers de mapping
# ══════════════════════════════════════════════════════════════════════════════

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFD", s.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[\s\-_/]+", "", s)


def load_full_config() -> dict:
    if not CONFIG_PATH.exists():
        return {"client_plant_mapping": {}, "plants": {}}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_full_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def find_plant_for_client(cfg: dict, client_number: str) -> str | None:
    """Retourne le nom de l'usine associée à ce N° Client."""
    mapping = cfg.get("client_plant_mapping", {})
    # Correspondance exacte d'abord
    if client_number in mapping:
        return mapping[client_number]
    # Correspondance normalisée
    cn = _norm(client_number)
    for k, v in mapping.items():
        if _norm(k) == cn:
            return v
    return None


def find_dept_for_phone(cfg: dict, plant: str, phone: str) -> tuple[str | None, dict]:
    """Retourne (nom_dept, info_dept) pour un numéro d'appel dans une usine."""
    phone_norm = re.sub(r"\s+", "", phone)
    plant_cfg = cfg.get("plants", {}).get(plant, {})
    for dept_name, dept_info in plant_cfg.get("departments", {}).items():
        for p in dept_info.get("phone_numbers", []):
            if re.sub(r"\s+", "", p) == phone_norm:
                return dept_name, dept_info
    return None, {}


def compute_dept_breakdown(cfg: dict, plant: str, contracts: list) -> dict:
    """
    Regroupe les TOTAL CONTRAT par département.
    Retourne {dept_name: {cost_center_id, budget, spent, contracts:[...]}}
    """
    plant_cfg = cfg.get("plants", {}).get(plant, {})
    result: dict[str, dict] = {}

    # Initialiser tous les départements
    for dept_name, dept_info in plant_cfg.get("departments", {}).items():
        result[dept_name] = {
            "cost_center_id": dept_info.get("cost_center_id", "—"),
            "budget": float(dept_info.get("budget", 0)),
            "spent": 0.0,
            "contracts": [],
        }

    # Répartir les contrats
    unassigned = []
    for c in contracts:
        phone = c.phone_number or ""
        dept_name, _ = find_dept_for_phone(cfg, plant, phone)
        if dept_name and dept_name in result:
            result[dept_name]["spent"] += c.total_contrat
            result[dept_name]["contracts"].append(c)
        else:
            unassigned.append(c)

    if unassigned:
        result["⚠️ Non assigné"] = {
            "cost_center_id": "—",
            "budget": 0.0,
            "spent": sum(c.total_contrat for c in unassigned),
            "contracts": unassigned,
        }

    return result


# ══════════════════════════════════════════════════════════════════════════════
# Logo & En-tête
# ══════════════════════════════════════════════════════════════════════════════
logo_path = ROOT_DIR / "public" / "logo.png"
if logo_path.exists():
    st.logo(str(logo_path), size="large")

st.title("YAZAKI · Extracteur de factures IAM")
st.caption(
    "Importez une facture Maroc Telecom → le système identifie automatiquement "
    "l'usine, les départements et calcule le budget restant par centre de coût."
)

# ══════════════════════════════════════════════════════════════════════════════
# Onglets
# ══════════════════════════════════════════════════════════════════════════════
tab_invoice, tab_config, tab_history = st.tabs(
    ["📄 Analyser la facture", "⚙️ Configuration", "📚 Historique"]
)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  ONGLET 1 — ANALYSER LA FACTURE                                         ║
# ╚══════════════════════════════════════════════════════════════════════════╝
with tab_invoice:

    upload_col, info_col = st.columns([2, 1])
    with upload_col:
        uploaded_files = st.file_uploader(
            "Téléchargez une ou plusieurs factures IAM (PDF)",
            type=["pdf"],
            accept_multiple_files=True,
        )
    with info_col:
        render_info_card(
            "Traitement automatique",
            "Le N° Client identifie l'usine. "
            "Chaque N° d'Appel est affecté à son département automatiquement."
        )

    # ── Détection OCR ────────────────────────────────────────────────────
    ocr_available = True
    ocr_import_error = None
    try:
        import easyocr   # noqa: F401
        import fitz      # noqa: F401
    except ImportError as e:
        ocr_available = False
        ocr_import_error = str(e)

    use_ocr = False
    first_bytes = None
    if uploaded_files:
        first_file = uploaded_files[0]
        fkey = f"pdf_{first_file.name}_{first_file.size}"
        if st.session_state.get("pdf_file_key") != fkey:
            st.session_state.pdf_bytes = first_file.read()
            st.session_state.pdf_file_key = fkey
        first_bytes = st.session_state.pdf_bytes

    if first_bytes:
        try:
            import fitz
            doc = fitz.open(stream=first_bytes, filetype="pdf")
            is_scanned = all(
                len(doc[i].get_text().strip()) < 80
                for i in range(min(3, len(doc)))
            )
            doc.close()
        except Exception:
            is_scanned = False

        if is_scanned and ocr_available:
            st.warning("⚠️ PDF scanné détecté — mode OCR activé automatiquement.")
            use_ocr = True
        elif is_scanned and not ocr_available:
            st.error(f"⚠️ PDF scanné mais OCR indisponible : `{ocr_import_error}`")
        elif ocr_available:
            use_ocr = st.toggle("🔍 Forcer le mode OCR", value=False)

    # ── Bouton extraction ─────────────────────────────────────────────────
    extract_clicked = st.button(
        "⚡ Extraire & Analyser",
        type="primary",
        disabled=not uploaded_files,
    )

    if "all_invoices" not in st.session_state:
        st.session_state.all_invoices = []

    # ── Fonction de traitement d'un fichier ───────────────────────────────
    def process_file(file_obj, ocr_eng):
        try:
            file_obj.seek(0)
            buf = io.BytesIO(file_obj.read())
            inv = parse_invoice(buf, ocr_engine=ocr_eng, progress_callback=None)
            inv.source_file = file_obj.name
            # %f = microseconds → unique even when multiple files finish in the same second
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            clean = re.sub(r"[^A-Za-z0-9_-]", "_", file_obj.name.rsplit(".", 1)[0])
            inv.invoice_number = f"{clean}_{ts}"
            return {"status": "ok", "invoice": inv, "filename": file_obj.name}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "filename": file_obj.name}

    # ── Lancement extraction ──────────────────────────────────────────────
    if extract_clicked and uploaded_files:
        ocr_engine = None
        if use_ocr:
            with st.spinner("Chargement OCR…"):
                ocr_engine, ocr_err = load_ocr_engine()
            if ocr_engine is None:
                st.error(f"❌ OCR : `{ocr_err}`")
                st.stop()

        st.session_state.all_invoices = []

        # Sequential processing — NOT ThreadPoolExecutor.
        # Parallel threads caused two bugs:
        #   1. All files finished in the same second → identical invoice_number
        #      timestamps → every file after the first was rejected as a duplicate.
        #   2. SQLite does not support concurrent writes; parallel DB transactions
        #      from multiple threads caused locks and silent failures.
        with st.spinner(f"Extraction de {len(uploaded_files)} fichier(s)…"):
            for i, file_obj in enumerate(uploaded_files, start=1):
                res = process_file(file_obj, ocr_engine)
                if res["status"] == "ok":
                    st.session_state.all_invoices.append(res["invoice"])
                else:
                    st.error(f"❌ {res['filename']} : {res['message']}")

    # ── Affichage des résultats ───────────────────────────────────────────
    invoices_list = st.session_state.all_invoices
    cfg = load_full_config()

    if invoices_list:
        for inv in invoices_list:
            st.divider()
            st.subheader(f"📄 {inv.source_file}")

            # ── Identification automatique de l'usine ─────────────────
            client_num = inv.client_number or ""
            plant = find_plant_for_client(cfg, client_num)

            col_meta1, col_meta2, col_meta3, col_meta4 = st.columns(4)
            col_meta1.metric("N° Client", client_num or "—")
            col_meta2.metric("Usine détectée", plant or "❓ Inconnue")
            col_meta3.metric("N° Facture", inv.invoice_number or "—")
            col_meta4.metric("Total TTC", fmt_money(inv.total))

            if not plant:
                st.warning(
                    f"⚠️ Le N° Client `{client_num}` n'est pas mappé à une usine. "
                    "Ajoutez-le dans l'onglet **⚙️ Configuration**."
                )
                continue

            # ── Traitement budgétaire cumulatif ────────────────────────
            result = None  # Initialize before try so it's accessible below
            is_duplicate = False

            try:
                result = budget_tracker.process_invoice(inv, plant, cfg)

                # Résumé du traitement
                st.success(
                    f"✅ Facture traitée : {result.contracts_processed} contrat(s), "
                    f"{fmt_money(result.total_deducted)} déduit(s) de "
                    f"{len(result.departments_affected)} département(s)"
                )

                if result.unassigned_contracts:
                    st.warning(
                        f"⚠️ {len(result.unassigned_contracts)} contrat(s) non assigné(s) "
                        "(numéros non reconnus)"
                    )

            except DuplicateInvoiceError as e:
                st.warning(f"⚠️ {e.message}")
                is_duplicate = True
            except ValidationError as e:
                st.error(f"❌ Validation : {e.message}")
            except BudgetProcessingError as e:
                st.error(f"❌ Erreur budget : {e.message}")

            # ── Affichage de l'état budgétaire persistant ──────────────
            dept_statuses = budget_tracker.get_department_status(plant)

            if dept_statuses:
                st.markdown(f"### 🏭 Usine : **{plant}** — État budgétaire cumulatif")

                # ── KPIs globaux ────────────────────────────────────────
                #
                # Chain logic (per department, cumulative across invoices):
                #   Facture #1 → Budget Alloué = 25 000  Dépenses = 3 000  Reste = 22 000
                #   Facture #2 → Budget Alloué = 22 000  Dépenses = 4 000  Reste = 18 000
                #   Facture #3 → Budget Alloué = 18 000  Dépenses = 2 000  Reste = 16 000
                #
                # "Budget Alloué" for the CURRENT invoice = what was available BEFORE
                # this invoice ran = remaining_after + deducted_by_this_invoice.
                # (dept_statuses is fetched AFTER process_invoice so remaining_budget
                #  already reflects this invoice's deductions.)
                #
                total_remaining = sum(d.remaining_budget for d in dept_statuses)
                total_spent_cumul = sum(d.total_spent for d in dept_statuses)

                if result is not None:
                    # New invoice just processed: show the chain correctly
                    budget_alloue = total_remaining + result.total_deducted
                    this_invoice_charges = result.total_deducted
                    label_alloue = "Budget Alloué (avant cette facture)"
                    label_depenses = "Dépenses — cette facture"
                else:
                    # Duplicate / read-only view: show cumulative state
                    budget_alloue = sum(d.initial_budget for d in dept_statuses)
                    this_invoice_charges = total_spent_cumul
                    label_alloue = "Budget Initial (cumulatif)"
                    label_depenses = "Total dépensé (cumulatif)"

                k1, k2, k3 = st.columns(3)
                k1.metric(label_alloue, fmt_money(budget_alloue))
                k2.metric(
                    label_depenses,
                    fmt_money(this_invoice_charges),
                    delta=f"-{fmt_money(this_invoice_charges)}",
                    delta_color="inverse",
                )
                k3.metric(
                    "Reste disponible",
                    fmt_money(total_remaining),
                    delta=fmt_money(total_remaining),
                    delta_color="normal" if total_remaining >= 0 else "inverse",
                )

                if budget_alloue > 0:
                    pct = min(1.0, this_invoice_charges / budget_alloue)
                    pct_cumul = min(1.0, total_spent_cumul / sum(d.initial_budget for d in dept_statuses)) \
                        if sum(d.initial_budget for d in dept_statuses) > 0 else 0
                    st.progress(pct_cumul, text=f"Utilisation globale (cumulatif) : {pct_cumul*100:.1f}%")
                if total_remaining < 0:
                    st.error(f"🚨 Dépassement budgétaire global : {fmt_money(abs(total_remaining))}")

                # ── Tableau par département ────────────────────────────
                st.markdown("#### 📊 Détail par département")

                rows = []
                for d in dept_statuses:
                    pct_used = (d.total_spent / d.initial_budget * 100) if d.initial_budget > 0 else 0
                    if d.budget_status == "over-budget":
                        status_icon = "🔴 Dépassement"
                    elif d.budget_status == "critical":
                        status_icon = "🟠 Critique"
                    elif pct_used > 50:
                        status_icon = "🟡 Attention"
                    else:
                        status_icon = "🟢 OK"

                    rows.append({
                        "Département": d.department_name,
                        "Cost Center ID": d.cost_center_id,
                        "Budget Initial (MAD)": d.initial_budget,
                        "Total Dépensé (MAD)": d.total_spent,
                        "Restant (MAD)": d.remaining_budget,
                        "% Utilisé": f"{pct_used:.1f}%",
                        "Statut": status_icon,
                    })

                df_breakdown = pd.DataFrame(rows)
                # Afficher seulement les départements avec des dépenses
                df_display = df_breakdown[df_breakdown["Total Dépensé (MAD)"] > 0].copy()

                if not df_display.empty:
                    st.dataframe(
                        df_display,
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "Budget Initial (MAD)": st.column_config.NumberColumn(format="%.2f MAD"),
                            "Total Dépensé (MAD)": st.column_config.NumberColumn(format="%.2f MAD"),
                            "Restant (MAD)": st.column_config.NumberColumn(format="%.2f MAD"),
                        },
                    )
                else:
                    st.info("Aucune dépense enregistrée pour cette usine.")

            # ── Détail des contrats par département (expandable) ───────
            breakdown = compute_dept_breakdown(cfg, plant, inv.contracts)
            for dept_name, d in breakdown.items():
                if not d["contracts"]:
                    continue
                with st.expander(
                    f"📋 {dept_name} — {len(d['contracts'])} contrat(s) "
                    f"— {fmt_money(d['spent'])} MAD"
                ):
                    st.caption(f"Centre de coût : **{d['cost_center_id']}**")
                    detail_rows = []
                    for c in d["contracts"]:
                        detail_rows.append({
                            "N° d'Appel": c.phone_number or "—",
                            "Type de contrat": c.contract_type,
                            "Période": f"{c.period_start or '—'} → {c.period_end or '—'}",
                            "Total Contrat (MAD)": c.total_contrat,
                        })
                    st.dataframe(
                        pd.DataFrame(detail_rows),
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "Total Contrat (MAD)": st.column_config.NumberColumn(format="%.2f MAD"),
                        },
                    )

            # ── Sauvegarde SQLite (facture) ────────────────────────────
            depts_active = [
                n for n, d in breakdown.items()
                if d["contracts"] and n != "⚠️ Non assigné"
            ]
            dept_label = ", ".join(depts_active[:3]) + ("…" if len(depts_active) > 3 else "")
            record = save_invoice_record(inv, plant, dept_label or "Multi-depts", "IAM")
            try:
                invoice_id = db.save_invoice(record)
                st.caption(f"💾 Sauvegardé SQLite (ID {invoice_id})")
            except Exception as exc:
                st.caption(f"⚠️ SQLite : {exc}")

            # ── Téléchargement Excel ───────────────────────────────────
            excel_data = contracts_to_excel(inv, plant=plant)
            st.download_button(
                label="📥 Télécharger Excel",
                data=excel_data,
                file_name=safe_filename(f"Facture_{inv.source_file}") + ".xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

    else:
        st.info("📂 Importez un ou plusieurs PDF et cliquez sur **⚡ Extraire & Analyser**.")


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  ONGLET 2 — CONFIGURATION                                               ║
# ╚══════════════════════════════════════════════════════════════════════════╝
with tab_config:
    cfg = load_full_config()

    st.subheader("🗂️ Mapping N° Client → Usine")
    st.caption("Associez chaque N° Client IAM à une usine YAZAKI.")

    client_map = cfg.get("client_plant_mapping", {})
    cm_rows = [{"N° Client": k, "Usine": v} for k, v in client_map.items()]
    cm_df = pd.DataFrame(cm_rows) if cm_rows else pd.DataFrame(columns=["N° Client", "Usine"])

    edited_cm = st.data_editor(
        cm_df,
        num_rows="dynamic",
        use_container_width=True,
        key="cm_editor",
    )

    st.divider()
    st.subheader("🏭 Départements par usine")

    plants_cfg = cfg.get("plants", {})
    plant_names = list(plants_cfg.keys())

    if not plant_names:
        st.info("Aucune usine configurée. Ajoutez un mapping N° Client → Usine ci-dessus et sauvegardez.")
    else:
        selected_plant = st.selectbox("Usine à configurer", options=plant_names)

        dept_cfg = plants_cfg.get(selected_plant, {}).get("departments", {})
        dept_rows = []
        for dname, dinfo in dept_cfg.items():
            dept_rows.append({
                "Département": dname,
                "Cost Center ID": dinfo.get("cost_center_id", ""),
                "Budget (MAD)": float(dinfo.get("budget", 0)),
                "Nb téléphones": len(dinfo.get("phone_numbers", [])),
            })

        dept_df = pd.DataFrame(dept_rows) if dept_rows else pd.DataFrame(
            columns=["Département", "Cost Center ID", "Budget (MAD)", "Nb téléphones"]
        )
        edited_dept = st.data_editor(
            dept_df[["Département", "Cost Center ID", "Budget (MAD)"]],
            num_rows="dynamic",
            use_container_width=True,
            key="dept_editor",
        )

        st.divider()
        st.subheader("📱 Affectation des numéros d'appel")
        st.caption(
            "Associez chaque N° d'Appel à un département. "
            "Format : `06 XX XX XX XX` — un numéro par ligne."
        )

        dept_options = list(dept_cfg.keys())
        if dept_options:
            sel_dept = st.selectbox("Département", options=dept_options, key="phone_dept_sel")
            current_phones = "\n".join(dept_cfg.get(sel_dept, {}).get("phone_numbers", []))
            new_phones_raw = st.text_area(
                f"Numéros pour {sel_dept}",
                value=current_phones,
                height=200,
                help="Un numéro par ligne.",
                key="phone_ta",
            )

    # ── Bouton Sauvegarder ────────────────────────────────────────────────
    if st.button("💾 Sauvegarder la configuration", type="primary"):
        # Reconstruire client_plant_mapping
        new_cm: dict[str, str] = {}
        for _, row in edited_cm.iterrows():
            k = str(row.get("N° Client", "")).strip()
            v = str(row.get("Usine", "")).strip()
            if k and v:
                new_cm[k] = v
        cfg["client_plant_mapping"] = new_cm

        # Reconstruire départements pour l'usine sélectionnée
        if plant_names:
            new_depts: dict[str, dict] = {}
            for _, row in edited_dept.iterrows():
                dname = str(row.get("Département", "")).strip()
                if not dname:
                    continue
                old_info = dept_cfg.get(dname, {})
                new_depts[dname] = {
                    "cost_center_id": str(row.get("Cost Center ID", "")).strip(),
                    "budget": float(row.get("Budget (MAD)", 0) or 0),
                    "phone_numbers": old_info.get("phone_numbers", []),
                }

            # Mettre à jour les numéros du département sélectionné
            if dept_options and sel_dept in new_depts:
                phones_list = [
                    p.strip()
                    for p in new_phones_raw.splitlines()
                    if p.strip()
                ]
                new_depts[sel_dept]["phone_numbers"] = phones_list

            if selected_plant not in cfg["plants"]:
                cfg["plants"][selected_plant] = {}
            cfg["plants"][selected_plant]["departments"] = new_depts

            # Ajouter les nouvelles usines issues du mapping client
            for plant_val in new_cm.values():
                if plant_val not in cfg["plants"]:
                    cfg["plants"][plant_val] = {"departments": {}}

        save_full_config(cfg)
        # Re-sync departments table with new config
        budget_tracker.init_departments(cfg)
        st.success("✅ Configuration sauvegardée !")
        st.rerun()

    # ── Gestion budgétaire ────────────────────────────────────────────────
    st.divider()
    st.subheader("💰 Gestion budgétaire")
    st.caption("Réinitialisez ou ajustez le budget d'un département.")

    if plant_names:
        budget_plant = st.selectbox("Usine", options=plant_names, key="budget_plant_sel")
        dept_statuses = budget_tracker.get_department_status(budget_plant)
        dept_names_budget = [d.department_name for d in dept_statuses]

        if dept_names_budget:
            budget_dept = st.selectbox("Département", options=dept_names_budget, key="budget_dept_sel")

            # Afficher l'état actuel
            current = next((d for d in dept_statuses if d.department_name == budget_dept), None)
            if current:
                bc1, bc2, bc3 = st.columns(3)
                bc1.metric("Budget initial", fmt_money(current.initial_budget))
                bc2.metric("Dépensé", fmt_money(current.total_spent))
                bc3.metric("Restant", fmt_money(current.remaining_budget))

            col_reset, col_adjust = st.columns(2)

            with col_reset:
                st.markdown("**🔄 Réinitialiser le budget**")
                new_budget_val = st.number_input(
                    "Nouveau budget (MAD)", min_value=0.01, value=25000.0,
                    step=1000.0, key="reset_budget_input"
                )
                if st.button("Réinitialiser", key="btn_reset"):
                    try:
                        budget_tracker.reset_budget(budget_plant, budget_dept, new_budget_val)
                        st.success(f"✅ Budget de {budget_dept} réinitialisé à {fmt_money(new_budget_val)}")
                        st.rerun()
                    except (ValidationError, BudgetProcessingError) as e:
                        st.error(f"❌ {e.message}")

            with col_adjust:
                st.markdown("**📝 Ajuster le budget**")
                adjust_val = st.number_input(
                    "Montant (+/-) MAD", value=0.0, step=500.0,
                    key="adjust_budget_input",
                    help="Positif = ajouter, Négatif = retirer"
                )
                if st.button("Appliquer l'ajustement", key="btn_adjust"):
                    try:
                        budget_tracker.adjust_budget(budget_plant, budget_dept, adjust_val)
                        st.success(f"✅ Ajustement de {fmt_money(adjust_val)} appliqué à {budget_dept}")
                        st.rerun()
                    except (ValidationError, BudgetProcessingError) as e:
                        st.error(f"❌ {e.message}")


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  ONGLET 3 — HISTORIQUE                                                  ║
# ╚══════════════════════════════════════════════════════════════════════════╝
with tab_history:
    hist_tab1, hist_tab2 = st.tabs(["📚 Factures", "📒 Transactions budgétaires"])

    with hist_tab1:
        st.subheader("📚 Factures enregistrées")

        col_r, col_c, _ = st.columns([1.5, 1.5, 3])
        with col_r:
            if st.button("🔄 Actualiser", use_container_width=True):
                st.rerun()
        with col_c:
            if st.button("🗑️ Vider l'historique", type="primary", use_container_width=True):
                try:
                    db.clear_all_invoices()
                    st.success("Base vidée !")
                    st.rerun()
                except Exception as e:
                    st.error(f"Erreur : {e}")

        try:
            records = db.list_invoices()
            if records:
                history_df = pd.DataFrame(records)
                desired_order = [
                    "id", "saved_at", "plant", "department", "invoice_number",
                    "invoice_date", "total", "montant_ht", "montant_ttc", "contracts_count",
                ]
                all_cols = history_df.columns.tolist()
                display_cols = (
                    [c for c in desired_order if c in all_cols]
                    + [c for c in all_cols if c not in desired_order]
                )
                st.dataframe(
                    history_df[display_cols].sort_values("id", ascending=False),
                    use_container_width=True,
                    hide_index=True,
                )
                st.caption(f"Total : {len(history_df)} facture(s)")
            else:
                st.info("Aucune facture enregistrée.")
        except Exception as e:
            st.error(f"Erreur de lecture : {e}")

    with hist_tab2:
        st.subheader("📒 Historique des transactions budgétaires")
        st.caption("Journal d'audit de toutes les modifications budgétaires.")

        # Filtres
        filter_col1, filter_col2 = st.columns(2)
        with filter_col1:
            tx_invoice_filter = st.text_input(
                "Filtrer par N° Facture", value="", key="tx_inv_filter"
            )
        with filter_col2:
            tx_limit = st.number_input(
                "Nombre max de résultats", min_value=10, max_value=1000,
                value=100, step=50, key="tx_limit"
            )

        try:
            transactions = budget_tracker.get_transactions(
                invoice_number=tx_invoice_filter or None,
                limit=int(tx_limit),
            )
            if transactions:
                tx_df = pd.DataFrame(transactions)
                
                # ─── HNA L-QALB DYAL L-7ISAB: SILSILA ───
                # 'old_budget' f l-base houwa l-reste li chwytato l-facture li qbel, yani houwa l-Budget Alloué d had l-facture!
                # 'amount' hiya d-dépense (les charges dyal had chhar)
                # 'new_budget' houwa le reste disponible li ghadi ymchi ready l l-facture li mra hadi
                
                tx_df = tx_df.rename(columns={
                    "old_budget": "Budget Alloué (Ancien Reste)",
                    "amount": "Total Dépenses",
                    "new_budget": "Le Reste Disponible"
                })
                
                display_tx_cols = [
                    "created_at", "plant_name", "department_name",
                    "invoice_number", "transaction_type",
                    "Budget Alloué (Ancien Reste)", 
                    "Total Dépenses", 
                    "Le Reste Disponible"
                ]
                
                available_cols = [c for c in display_tx_cols if c in tx_df.columns]
                
                st.dataframe(
                    tx_df[available_cols],
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Budget Alloué (Ancien Reste)": st.column_config.NumberColumn(format="%.2f MAD"),
                        "Total Dépenses": st.column_config.NumberColumn(format="%.2f MAD"),
                        "Le Reste Disponible": st.column_config.NumberColumn(format="%.2f MAD"),
                    },
                )
                st.caption(f"{len(transactions)} transaction(s) affichée(s)")
            else:
                st.info("Aucune transaction budgétaire enregistrée.")  
        except Exception as e:
                st.error(f"Erreur : {e}")