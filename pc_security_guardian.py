"""Module de Cybersécurité Défensive locale (Blue Team / SOC Personnel Windows) pour ORYX Assistance.

Principes de sécurité stricts :
- 100 % défensif et auditable : lecture seule par défaut (pare-feu, Windows Defender,
  ports ouverts, connexions réseau actives, clés de démarrage, processus suspects, SHA-256).
- Liste blanche statique de commandes PowerShell (jamais de `shell=True`, jamais
  d'exécution de commandes arbitraires fournies par l'utilisateur).
- Destiné exclusivement à une session authentifiée locale (`127.0.0.1` / `::1`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PS_BIN = "powershell.exe"
_PS_TIMEOUT_SEC = 8

_RISKY_EXPOSED_PORTS: dict[int, str] = {
    21: "FTP (non chiffré)",
    23: "Telnet (non chiffré)",
    135: "RPC Windows",
    139: "NetBIOS",
    445: "SMB Partage fichiers",
    1433: "SQL Server",
    3306: "MySQL",
    3389: "RDP Bureau à distance",
    5432: "PostgreSQL",
    5900: "VNC",
    6379: "Redis",
}

_SUSPICIOUS_PATH_RE = re.compile(
    r"(?:\\appdata\\local\\temp\\|\\temp\\|\\downloads\\|\\public\\|powershell.+-(?:enc|encodedcommand)\b|\.vbs\b|\.hta\b)",
    re.IGNORECASE,
)
_DOUBLE_EXT_RE = re.compile(
    r"\.(?:pdf|doc|docx|xls|xlsx|jpg|jpeg|png|mp3|mp4|txt)\.(?:exe|scr|bat|cmd|ps1|vbs|js|msi)$",
    re.IGNORECASE,
)


def _run_ps_json(ps_script: str, *, timeout: int = _PS_TIMEOUT_SEC) -> Any:
    """Exécute un script PowerShell statique en liste blanche et parse sa sortie JSON."""
    if platform.system().lower() != "windows":
        return None
    try:
        proc = subprocess.run(
            [
                _PS_BIN,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        return json.loads(raw)
    except Exception as exc:
        logger.debug("Inspection PowerShell défensive indisponible : %s", exc)
        return None


def _as_list(obj: Any) -> list[dict[str, Any]]:
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        return [obj]
    return []


def _check_firewall() -> list[dict[str, Any]]:
    data = _run_ps_json(
        "Get-NetFirewallProfile | Select-Object Name, Enabled | ConvertTo-Json -Compress"
    )
    out: list[dict[str, Any]] = []
    for row in _as_list(data):
        out.append(
            {
                "profile": str(row.get("Name") or ""),
                "enabled": bool(row.get("Enabled")),
            }
        )
    return out


def _check_defender() -> dict[str, Any]:
    data = _run_ps_json(
        "Get-MpComputerStatus | Select-Object AntivirusEnabled, RealTimeProtectionEnabled, "
        "IoavProtectionEnabled, AntivirusSignatureAge, QuickScanAge, IsTamperProtected "
        "| ConvertTo-Json -Compress"
    )
    if not isinstance(data, dict):
        return {"available": False}
    return {
        "available": True,
        "antivirus_enabled": bool(data.get("AntivirusEnabled")),
        "realtime_protection": bool(data.get("RealTimeProtectionEnabled")),
        "ioav_protection": bool(data.get("IoavProtectionEnabled")),
        "tamper_protected": bool(data.get("IsTamperProtected")),
        "signature_age_days": data.get("AntivirusSignatureAge"),
        "quick_scan_age_days": data.get("QuickScanAge"),
    }


def _check_listening_ports() -> list[dict[str, Any]]:
    script = (
        "$procs = @{}; Get-Process | ForEach-Object { $procs[$_.Id] = $_.ProcessName }; "
        "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
        "Select-Object LocalAddress, LocalPort, OwningProcess | "
        "ForEach-Object { [PSCustomObject]@{ "
        "addr = $_.LocalAddress; port = $_.LocalPort; pid = $_.OwningProcess; "
        "proc = if ($procs.ContainsKey($_.OwningProcess)) { $procs[$_.OwningProcess] } else { 'inconnu' } "
        "} } | Sort-Object port -Unique | Select-Object -First 40 | ConvertTo-Json -Compress"
    )
    rows = _as_list(_run_ps_json(script))
    ports: list[dict[str, Any]] = []
    for row in rows:
        addr = str(row.get("addr") or "")
        port = int(row.get("port") or 0)
        exposed = addr in ("0.0.0.0", "::", "*")
        risk_label = _RISKY_EXPOSED_PORTS.get(port, "") if exposed else ""
        ports.append(
            {
                "address": addr,
                "port": port,
                "pid": int(row.get("pid") or 0),
                "process": str(row.get("proc") or "inconnu"),
                "exposed_network": exposed,
                "risk": risk_label,
            }
        )
    return ports


def _check_active_connections() -> list[dict[str, Any]]:
    script = (
        "$procs = @{}; Get-Process | ForEach-Object { $procs[$_.Id] = $_.ProcessName }; "
        "Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue | "
        "Where-Object { $_.RemoteAddress -notin @('127.0.0.1','::1','0.0.0.0') } | "
        "Select-Object RemoteAddress, RemotePort, LocalPort, OwningProcess | "
        "ForEach-Object { [PSCustomObject]@{ "
        "remote = $_.RemoteAddress; rport = $_.RemotePort; lport = $_.LocalPort; pid = $_.OwningProcess; "
        "proc = if ($procs.ContainsKey($_.OwningProcess)) { $procs[$_.OwningProcess] } else { 'inconnu' } "
        "} } | Select-Object -First 25 | ConvertTo-Json -Compress"
    )
    rows = _as_list(_run_ps_json(script))
    return [
        {
            "remote_ip": str(r.get("remote") or ""),
            "remote_port": int(r.get("rport") or 0),
            "process": str(r.get("proc") or "inconnu"),
            "pid": int(r.get("pid") or 0),
        }
        for r in rows
    ]


def _check_startup_entries() -> list[dict[str, Any]]:
    script = (
        "$items = @(); "
        "foreach ($reg in @('HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run','HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run')) { "
        "  if (Test-Path $reg) { "
        "    $props = Get-ItemProperty $reg; "
        "    foreach ($p in $props.PSObject.Properties) { "
        "      if ($p.Name -notlike 'PS*') { "
        "        $items += [PSCustomObject]@{ scope=$reg; name=$p.Name; cmd=[string]$p.Value } "
        "      } "
        "    } "
        "  } "
        "}; $items | Select-Object -First 30 | ConvertTo-Json -Compress"
    )
    rows = _as_list(_run_ps_json(script))
    out: list[dict[str, Any]] = []
    for r in rows:
        cmd = str(r.get("cmd") or "")
        suspicious = bool(_SUSPICIOUS_PATH_RE.search(cmd))
        out.append(
            {
                "scope": "HKCU" if "HKCU" in str(r.get("scope") or "") else "HKLM",
                "name": str(r.get("name") or ""),
                "command": cmd[:220],
                "suspicious": suspicious,
            }
        )
    return out


def _check_suspicious_processes() -> list[dict[str, Any]]:
    script = (
        "Get-Process | Where-Object { $_.Path } | Select-Object Name, Id, Path, "
        "@{n='MB';e={[math]::Round($_.WorkingSet64/1MB,1)}} | "
        "Sort-Object MB -Descending | Select-Object -First 40 | ConvertTo-Json -Compress"
    )
    rows = _as_list(_run_ps_json(script))
    flagged: list[dict[str, Any]] = []
    for r in rows:
        path = str(r.get("Path") or "")
        if _SUSPICIOUS_PATH_RE.search(path):
            flagged.append(
                {
                    "name": str(r.get("Name") or ""),
                    "pid": int(r.get("Id") or 0),
                    "memory_mb": float(r.get("MB") or 0.0),
                    "path": path[:220],
                }
            )
    return flagged


def _check_workspace_hygiene() -> list[str]:
    notes: list[str] = []
    root = Path(__file__).resolve().parent
    gitignore = root / ".gitignore"
    if gitignore.is_file():
        content = gitignore.read_text(encoding="utf-8", errors="ignore")
        if ".env" not in content:
            notes.append("Le fichier .gitignore ne liste pas .env : risque de fuite de secrets lors d'un git push.")
    if not os.environ.get("DASHBOARD_PASSWORD"):
        notes.append("DASHBOARD_PASSWORD non défini dans l'environnement : configurez un mot de passe fort.")
    return notes


def run_security_audit() -> dict[str, Any]:
    """Exécute un audit défensif complet du PC Windows (lecture seule)."""
    is_win = platform.system().lower() == "windows"
    firewall = _check_firewall() if is_win else []
    defender = _check_defender() if is_win else {"available": False}
    ports = _check_listening_ports() if is_win else []
    connections = _check_active_connections() if is_win else []
    startup = _check_startup_entries() if is_win else []
    suspicious_procs = _check_suspicious_processes() if is_win else []
    hygiene_notes = _check_workspace_hygiene()

    score = 100
    alerts: list[dict[str, str]] = []
    recommendations: list[str] = []

    # 1. Évaluation Pare-feu
    disabled_fw = [f["profile"] for f in firewall if not f["enabled"]]
    if disabled_fw:
        score -= 22
        alerts.append(
            {
                "severity": "CRITIQUE",
                "title": f"Pare-feu Windows désactivé ({', '.join(disabled_fw)})",
                "detail": "Votre machine est exposée aux connexions entrantes non sollicitées.",
            }
        )
        recommendations.append(
            "Réactivez immédiatement le pare-feu Windows : `Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled True` (en PowerShell Admin)."
        )

    # 2. Évaluation Windows Defender
    if defender.get("available"):
        if not defender.get("realtime_protection"):
            score -= 25
            alerts.append(
                {
                    "severity": "CRITIQUE",
                    "title": "Protection temps réel Windows Defender désactivée",
                    "detail": "Les malwares ne sont pas bloqués à l'exécution.",
                }
            )
            recommendations.append("Réactivez la protection temps réel dans Sécurité Windows → Protection contre les virus et menaces.")
        sig_age = defender.get("signature_age_days")
        if isinstance(sig_age, (int, float)) and sig_age > 3:
            score -= 8
            alerts.append(
                {
                    "severity": "MOYEN",
                    "title": f"Signatures antivirus anciennes ({int(sig_age)} jours)",
                    "detail": "Les nouvelles menaces pourraient ne pas être détectées.",
                }
            )
            recommendations.append("Mettez à jour les définitions Defender : `Update-MpSignature`.")
        if not defender.get("tamper_protected"):
            score -= 6
            recommendations.append("Activez la Protection contre les falsifications (Tamper Protection) dans Sécurité Windows.")

    # 3. Ports exposés à risque
    risky_ports = [p for p in ports if p.get("risk")]
    if risky_ports:
        score -= min(20, 7 * len(risky_ports))
        for rp in risky_ports[:4]:
            alerts.append(
                {
                    "severity": "ÉLEVÉ",
                    "title": f"Port sensible exposé : {rp['port']} ({rp['risk']}) via {rp['process']}",
                    "detail": f"Écoute sur {rp['address']}:{rp['port']} (PID {rp['pid']}).",
                }
            )
        recommendations.append("Restreignez les ports sensibles au réseau privé ou bloquez-les dans le Pare-feu Windows.")

    # 4. Persistance au démarrage
    suspicious_startup = [s for s in startup if s.get("suspicious")]
    if suspicious_startup:
        score -= min(20, 10 * len(suspicious_startup))
        for ss in suspicious_startup[:3]:
            alerts.append(
                {
                    "severity": "ÉLEVÉ",
                    "title": f"Entrée de démarrage suspecte : {ss['name']} ({ss['scope']})",
                    "detail": ss["command"],
                }
            )
        recommendations.append("Inspectez les entrées de démarrage dans le Gestionnaire des tâches (onglet Applications de démarrage) et désactivez tout lanceur inconnu.")

    # 5. Processus depuis dossiers temporaires / Téléchargements
    if suspicious_procs:
        score -= min(20, 10 * len(suspicious_procs))
        for sp in suspicious_procs[:3]:
            alerts.append(
                {
                    "severity": "ÉLEVÉ",
                    "title": f"Processus lancé depuis un dossier temporaire : {sp['name']} (PID {sp['pid']})",
                    "detail": sp["path"],
                }
            )
        recommendations.append("Vérifiez la légitimité des exécutables tournant depuis Temp/Downloads et lancez une analyse Windows Defender.")

    for note in hygiene_notes:
        score -= 4
        recommendations.append(note)

    score = max(0, min(100, score))
    level = "BON" if score >= 80 else ("VIGILANCE" if score >= 55 else "CRITIQUE")
    if not recommendations:
        recommendations.append("Posture défensive saine. Maintenez Windows Update et les signatures Defender à jour.")

    # Rapport Markdown propre pour ORYX Assistance
    fw_summary = (
        ", ".join(f"{f['profile']}: {'ON' if f['enabled'] else 'OFF'}" for f in firewall)
        if firewall
        else "Non détecté"
    )
    def_summary = (
        f"Temps réel {'ON' if defender.get('realtime_protection') else 'OFF'} · "
        f"Signatures {defender.get('signature_age_days', '?')} j · "
        f"Tamper {'ON' if defender.get('tamper_protected') else 'OFF'}"
        if defender.get("available")
        else "Statut indisponible"
    )
    exposed_count = sum(1 for p in ports if p.get("exposed_network"))

    md_lines = [
        f"### Audit Cybersécurité Défensive du PC — Score **{score}/100 ({level})**",
        "",
        "| Contrôle | État observé |",
        "|---|---|",
        f"| Système | `{platform.system()} {platform.release()}` ({platform.node()}) |",
        f"| Pare-feu Windows | {fw_summary} |",
        f"| Windows Defender | {def_summary} |",
        f"| Ports TCP en écoute | `{len(ports)}` au total · `{exposed_count}` exposés réseau · `{len(risky_ports)}` à risque |",
        f"| Connexions sortantes actives | `{len(connections)}` établies |",
        f"| Programmes au démarrage | `{len(startup)}` entrées · `{len(suspicious_startup)}` suspecte(s) |",
        f"| Processus en dossier Temp/Downloads | `{len(suspicious_procs)}` détecté(s) |",
    ]
    if alerts:
        md_lines.append("")
        md_lines.append("**Alertes détectées :**")
        for a in alerts[:6]:
            md_lines.append(f"- **[{a['severity']}]** {a['title']} — {a['detail']}")
    md_lines.append("")
    md_lines.append("**Actions défensives recommandées :**")
    for rec in recommendations[:5]:
        md_lines.append(f"- {rec}")

    speech = (
        f"Audit cybersécurité terminé. Score de protection de votre PC : {score} sur 100, niveau {level.lower()}. "
        f"{len(alerts)} alerte détectée. "
        + (alerts[0]["title"] + "." if alerts else "Aucune menace immédiate détectée.")
    )

    return {
        "score": score,
        "level": level,
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "firewall": firewall,
        "defender": defender,
        "listening_ports": ports[:20],
        "active_connections": connections[:15],
        "startup_entries": startup[:20],
        "suspicious_processes": suspicious_procs,
        "alerts": alerts,
        "recommendations": recommendations,
        "markdown_report": "\n".join(md_lines),
        "speech_text": speech,
        "audited_at": datetime.now(timezone.utc).isoformat(),
    }


def trigger_defender_quick_scan() -> dict[str, Any]:
    """Déclenche une analyse antivirus rapide officielle Windows Defender (non destructive)."""
    if platform.system().lower() != "windows":
        return {"started": False, "message": "Windows Defender est disponible uniquement sous Windows."}
    try:
        subprocess.Popen(
            [
                _PS_BIN,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "Start-MpScan -ScanType QuickScan",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {
            "started": True,
            "message": "Analyse rapide Windows Defender (QuickScan) lancée en arrière-plan.",
        }
    except Exception as exc:
        return {
            "started": False,
            "message": f"Impossible de lancer Windows Defender : {exc}",
        }


def scan_local_file_security(raw_path: str) -> dict[str, Any]:
    """Calcule le SHA-256 et vérifie la signature numérique d'un fichier local (lecture seule)."""
    target = Path(str(raw_path or "").strip().strip('"')).expanduser()
    if not target.is_file():
        return {"ok": False, "error": "Fichier introuvable sur le PC."}
    size = target.stat().st_size
    if size > 150 * 1024 * 1024:
        return {"ok": False, "error": "Fichier trop volumineux (> 150 Mo) pour le hachage instantané."}

    sha = hashlib.sha256()
    with target.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            sha.update(chunk)
    digest = sha.hexdigest()
    double_ext = bool(_DOUBLE_EXT_RE.search(target.name))

    sig_status = "Non vérifié"
    if platform.system().lower() == "windows":
        escaped = str(target).replace("'", "''")
        sig_data = _run_ps_json(
            f"Get-AuthenticodeSignature -LiteralPath '{escaped}' | Select-Object Status, StatusMessage | ConvertTo-Json -Compress",
            timeout=5,
        )
        if isinstance(sig_data, dict):
            sig_status = str(sig_data.get("Status") or "Inconnu")

    return {
        "ok": True,
        "file_name": target.name,
        "path": str(target),
        "size_bytes": size,
        "sha256": digest,
        "double_extension_warning": double_ext,
        "signature_status": sig_status,
        "virustotal_url": f"https://www.virustotal.com/gui/file/{digest}",
    }


def get_pc_live_status() -> dict[str, Any]:
    """Retourne l'état matériel en direct du PC Windows (CPU, RAM, disque, batterie, uptime)."""
    is_win = platform.system().lower() == "windows"
    if not is_win:
        return {
            "ok": True,
            "hostname": platform.node(),
            "os": f"{platform.system()} {platform.release()}",
            "cpu_pct": None,
            "ram_used_gb": None,
            "ram_total_gb": None,
            "ram_pct": None,
            "disk_free_gb": None,
            "disk_total_gb": None,
            "battery_pct": None,
            "battery_charging": None,
            "uptime_hours": None,
            "markdown_report": f"### État du poste `{platform.node()}`\n\n- **Système** : `{platform.system()} {platform.release()}`",
            "speech_text": f"Votre machine {platform.node()} fonctionne sous {platform.system()}.",
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    script = (
        "$os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue; "
        "$cpu = Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue | Measure-Object -Property LoadPercentage -Average; "
        "$disk = Get-CimInstance Win32_LogicalDisk -Filter \"DeviceID='C:'\" -ErrorAction SilentlyContinue; "
        "$bat = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$totalRam = if ($os) { [math]::Round($os.TotalVisibleMemorySize / 1MB, 2) } else { $null }; "
        "$freeRam = if ($os) { [math]::Round($os.FreePhysicalMemory / 1MB, 2) } else { $null }; "
        "$usedRam = if ($totalRam -and $freeRam -ne $null) { [math]::Round($totalRam - $freeRam, 2) } else { $null }; "
        "$ramPct = if ($totalRam -and $totalRam -gt 0 -and $usedRam -ne $null) { [math]::Round(($usedRam / $totalRam) * 100, 1) } else { $null }; "
        "$uptimeH = if ($os -and $os.LastBootUpTime) { [math]::Round(((Get-Date) - $os.LastBootUpTime).TotalHours, 1) } else { $null }; "
        "[PSCustomObject]@{ "
        "cpu_pct = if ($cpu.Average -ne $null) { [math]::Round($cpu.Average, 1) } else { $null }; "
        "ram_used_gb = $usedRam; ram_total_gb = $totalRam; ram_pct = $ramPct; "
        "disk_free_gb = if ($disk) { [math]::Round($disk.FreeSpace / 1GB, 1) } else { $null }; "
        "disk_total_gb = if ($disk) { [math]::Round($disk.Size / 1GB, 1) } else { $null }; "
        "battery_pct = if ($bat) { [int]$bat.EstimatedChargeRemaining } else { $null }; "
        "battery_status = if ($bat) { [int]$bat.BatteryStatus } else { $null }; "
        "uptime_hours = $uptimeH "
        "} | ConvertTo-Json -Compress"
    )
    raw = _run_ps_json(script, timeout=8) or {}
    if not isinstance(raw, dict):
        raw = {}

    cpu_pct = raw.get("cpu_pct")
    ram_used = raw.get("ram_used_gb")
    ram_total = raw.get("ram_total_gb")
    ram_pct = raw.get("ram_pct")
    disk_free = raw.get("disk_free_gb")
    disk_total = raw.get("disk_total_gb")
    bat_pct = raw.get("battery_pct")
    bat_status = raw.get("battery_status")
    bat_charging = (bat_status in (2, 6, 7, 8, 9)) if isinstance(bat_status, int) else None
    uptime_h = raw.get("uptime_hours")

    bat_label = (
        f"{bat_pct}% ({'en charge' if bat_charging else 'sur batterie'})"
        if bat_pct is not None
        else "Secteur / fixe"
    )
    ram_label = (
        f"{ram_used} Go / {ram_total} Go ({ram_pct}%)"
        if ram_used is not None and ram_total is not None
        else "Indisponible"
    )
    disk_label = (
        f"{disk_free} Go libres / {disk_total} Go"
        if disk_free is not None and disk_total is not None
        else "Indisponible"
    )

    md_lines = [
        f"### État temps réel du PC `{platform.node()}`",
        "",
        "| Ressource | Mesure en direct |",
        "|---|---|",
        f"| Système | `{platform.system()} {platform.release()}` |",
        f"| Processeur (CPU) | `{cpu_pct if cpu_pct is not None else '?'}%` |",
        f"| Mémoire (RAM) | `{ram_label}` |",
        f"| Disque C: | `{disk_label}` |",
        f"| Batterie | `{bat_label}` |",
        f"| Temps d'activité | `{uptime_h if uptime_h is not None else '?'} h` |",
    ]
    speech_parts = [f"État de votre PC {platform.node()}."]
    if cpu_pct is not None:
        speech_parts.append(f"Processeur à {int(round(float(cpu_pct)))} pour cent.")
    if ram_pct is not None:
        speech_parts.append(f"Mémoire vive utilisée à {int(round(float(ram_pct)))} pour cent.")
    if disk_free is not None:
        speech_parts.append(f"{disk_free} gigaoctets libres sur le disque C.")
    if bat_pct is not None:
        speech_parts.append(
            f"Batterie à {bat_pct} pour cent" + (", en charge." if bat_charging else ".")
        )

    return {
        "ok": True,
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "cpu_pct": cpu_pct,
        "ram_used_gb": ram_used,
        "ram_total_gb": ram_total,
        "ram_pct": ram_pct,
        "disk_free_gb": disk_free,
        "disk_total_gb": disk_total,
        "battery_pct": bat_pct,
        "battery_charging": bat_charging,
        "uptime_hours": uptime_h,
        "markdown_report": "\n".join(md_lines),
        "speech_text": " ".join(speech_parts),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def execute_safe_pc_action(action_name: str, *, base_url: str = "http://localhost:8080") -> dict[str, Any]:
    """Exécute uniquement une action PC locale non destructive inscrite en liste blanche."""
    action = str(action_name or "").strip().casefold()
    if action == "pc_status":
        data = get_pc_live_status()
        return {"ok": True, "action": action, "message": data["speech_text"], "data": data}
    if action == "security_audit":
        data = run_security_audit()
        return {"ok": True, "action": action, "message": data["speech_text"], "data": data}
    if action == "defender_quick_scan":
        data = trigger_defender_quick_scan()
        return {"ok": bool(data.get("started")), "action": action, "message": data["message"], "data": data}
    if action in ("open_oryx_sport", "open_oryx_assistance"):
        import webbrowser

        target_url = f"{base_url.rstrip('/')}/" if action == "open_oryx_sport" else f"{base_url.rstrip('/')}/oryx-assistance"
        try:
            webbrowser.open(target_url)
            label = "ORYX Sport" if action == "open_oryx_sport" else "ORYX AI"
            return {"ok": True, "action": action, "message": f"Ouverture de {label} dans votre navigateur.", "url": target_url}
        except Exception as exc:
            return {"ok": False, "action": action, "message": f"Impossible d'ouvrir le navigateur : {exc}"}
    return {"ok": False, "action": action, "message": "Action non autorisée par la politique de sécurité locale."}


_WHITELISTED_APPS: dict[str, tuple[str, str, str]] = {
    # clé -> (libellé parlé, type: 'uri'|'url'|'exe', cible statique)
    "whatsapp": ("WhatsApp", "uri", "whatsapp:"),
    "whatsapp_web": ("WhatsApp Web", "url", "https://web.whatsapp.com"),
    "youtube": ("YouTube", "url", "https://www.youtube.com"),
    "google": ("Google", "url", "https://www.google.com"),
    "gmail": ("Gmail", "url", "https://mail.google.com"),
    "github": ("GitHub", "url", "https://github.com"),
    "calculatrice": ("la Calculatrice Windows", "exe", "calc.exe"),
    "bloc_notes": ("le Bloc-notes", "exe", "notepad.exe"),
    "explorateur": ("l'Explorateur de fichiers", "exe", "explorer.exe"),
    "parametres": ("les Paramètres Windows", "uri", "ms-settings:"),
}


def open_whitelisted_app(app_key: str) -> dict[str, Any]:
    """Ouvre une application ou un site officiel en liste blanche stricte sur le PC local."""
    import webbrowser

    entry = _WHITELISTED_APPS.get(str(app_key or "").strip().casefold())
    if entry is None:
        return {"ok": False, "message": "Cette application n'est pas dans la liste blanche locale."}
    label, kind, target = entry
    try:
        if kind == "url":
            webbrowser.open(target)
        elif kind == "uri":
            if platform.system().lower() == "windows":
                try:
                    os.startfile(target)  # type: ignore[attr-defined]
                except OSError:
                    if app_key == "whatsapp":
                        webbrowser.open("https://web.whatsapp.com")
                    else:
                        raise
            else:
                webbrowser.open(target)
        elif kind == "exe" and platform.system().lower() == "windows":
            subprocess.Popen([target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return {"ok": False, "message": f"Ouverture de {label} disponible uniquement sous Windows."}
        return {"ok": True, "app": app_key, "message": f"J'ouvre {label}."}
    except Exception as exc:
        return {"ok": False, "app": app_key, "message": f"Impossible d'ouvrir {label} : {exc}"}


