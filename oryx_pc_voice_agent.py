#!/usr/bin/env python3
"""Agent Vocal Windows Mains Libres pour ORYX AI (Assistant Personnel).

Permet de discuter avec ORYX AI directement depuis le microphone du PC Windows
sans toucher au clavier, à la souris ni au navigateur :
- Synthèse vocale Windows native (`System.Speech.Synthesis`) en français (0 dépendance lourde).
- Écoute micro continue :
  1. Via `SpeechRecognition` (+ `PyAudio`) si installés dans `.venv` (dictée libre FR haute précision).
  2. Repli automatique sur Windows SAPI (`System.Speech.Recognition`, natif Windows sans installation).
- Mot-clé « ORYX » nettoyé automatiquement (avec tolérance phonétique FR) et mode écoute directe
  actif par défaut afin qu'ORYX réponde immédiatement à chaque question parlée.
- Connecté directement au cerveau `OryxAssistanceEngine` (Web RAG, Gemini Google Search, Compute C++/Rust,
  Colab/Ollama) et aux actions locales défensives sur liste blanche (`pc_security_guardian`).
- Sauvegarde chaque échange dans SQLite (`TerminatAIAPIService`) afin que la conversation apparaisse
  en direct dans le dashboard web `http://localhost:8080/oryx-assistance`.
"""

from __future__ import annotations

import argparse
import base64
import logging
import os
import platform
import re
import subprocess
import sys
import time
from typing import Any

from pc_security_guardian import execute_safe_pc_action, open_whitelisted_app
from terminat_ai_api import TerminatAIAPIService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] oryx-voice-pc: %(message)s",
)
logger = logging.getLogger("oryx_pc_voice_agent")

_WAKE_PATTERNS = (
    r"\b(?:hey|ok|salut|bonjour|dis|allo|allô)\s+(?:oryx|orix|aurix|horix|orixe|orics|orique|or\s*x|hors\s*x|alors\s*x|au\s*rix)\b",
    r"\b(?:oryx|orix|aurix|horix|orixe|orics|orique|au\s*rix)\b",
    r"^(?:alors\s+x|hors\s+x|or\s+x|o\s*r\s*y\s*x)\b",
    r"^(?:boris|doris|loris|morris)\b(?=\s+(?:quel|quelle|quels|quelles|qui|quand|comment|pourquoi|o[ùu]|est-ce|dis|donne|fais|lance|ouvre|calcule|c'est|c est))",
)
_WAKE_RE = re.compile("|".join(_WAKE_PATTERNS), re.IGNORECASE)
_STOP_PHRASES = (
    "arrete oryx",
    "arrête oryx",
    "stop oryx",
    "au revoir oryx",
    "ferme oryx",
    "quitte oryx",
    "tais-toi oryx",
    "tais toi oryx",
)


def _clean_for_speech(text: str, max_chars: int = 520) -> str:
    """Nettoie le Markdown pour une lecture orale naturelle en français."""
    s = str(text or "")
    s = re.sub(r"```[\s\S]*?```", " Un bloc de code est affiché dans votre historique ORYX. ", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[#*_`>|]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        cut = s[:max_chars].rsplit(".", 1)[0]
        s = (cut + ".") if len(cut) > 120 else (s[:max_chars].rstrip() + "...")
    return s


def speak_windows_fr(text: str, *, rate: int = 1) -> None:
    """Prononce un texte à voix haute via Windows System.Speech.Synthesis (français)."""
    clean = _clean_for_speech(text)
    if not clean:
        return
    if platform.system().lower() != "windows":
        print(f"[ORYX VOIX] {clean}")
        return

    b64 = base64.b64encode(clean.encode("utf-8")).decode("ascii")
    safe_rate = max(-4, min(4, int(rate)))
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$fr = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'fr*' } | Select-Object -First 1; "
        "if ($fr) { $s.SelectVoice($fr.VoiceInfo.Name) }; "
        f"$s.Rate = {safe_rate}; "
        f"$txt = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}')); "
        "$s.Speak($txt)"
    )
    try:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            capture_output=True,
            timeout=45,
            check=False,
        )
    except Exception as exc:
        logger.warning("Synthèse vocale Windows indisponible : %s", exc)


def _listen_once_windows_sapi(timeout_sec: int = 12) -> str | None:
    """Reconnaissance vocale native Windows SAPI (sans librairie Python externe)."""
    if platform.system().lower() != "windows":
        return None
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$rec = $null; "
        "try { "
        "  $ci = New-Object System.Globalization.CultureInfo('fr-FR'); "
        "  $rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine($ci) "
        "} catch { "
        "  $rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine "
        "}; "
        "$rec.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
        "$rec.SetInputToDefaultAudioDevice(); "
        f"$res = $rec.Recognize([TimeSpan]::FromSeconds({max(4, min(25, int(timeout_sec)))})); "
        "if ($res -and $res.Text) { "
        "  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "  Write-Output $res.Text "
        "}"
    )
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout_sec + 6,
            check=False,
        )
        heard = (proc.stdout or "").strip()
        return heard or None
    except Exception as exc:
        logger.debug("SAPI indisponible : %s", exc)
        return None


def _detect_local_voice_action(utterance: str, *, base_url: str) -> dict[str, Any] | None:
    """Détecte les commandes locales PC en liste blanche non destructive."""
    low = utterance.casefold()
    if any(k in low for k in ("lance windows defender", "lancer windows defender", "scan defender", "analyse antivirus")):
        return execute_safe_pc_action("defender_quick_scan", base_url=base_url)

    wants_open = any(k in low for k in ("ouvre", "ouvrir", "lance", "lancer", "affiche", "afficher"))
    if not wants_open:
        return None

    if "oryx sport" in low or "dashboard sport" in low or "les matchs" in low:
        return execute_safe_pc_action("open_oryx_sport", base_url=base_url)
    if "oryx" in low or "assistant" in low:
        return execute_safe_pc_action("open_oryx_assistance", base_url=base_url)
    if "whatsapp" in low:
        return open_whitelisted_app("whatsapp")
    if "youtube" in low:
        return open_whitelisted_app("youtube")
    if "google" in low:
        return open_whitelisted_app("google")
    if "gmail" in low or "mes mails" in low or "mes emails" in low:
        return open_whitelisted_app("gmail")
    if "github" in low:
        return open_whitelisted_app("github")
    if "calculatrice" in low:
        return open_whitelisted_app("calculatrice")
    if "bloc-notes" in low or "bloc notes" in low or "notepad" in low:
        return open_whitelisted_app("bloc_notes")
    if "explorateur" in low or "mes fichiers" in low or "dossier" in low:
        return open_whitelisted_app("explorateur")
    if "paramètre" in low or "parametre" in low:
        return open_whitelisted_app("parametres")
    return None


def _strip_wake_word(text: str) -> tuple[bool, str]:
    """Vérifie si le mot-clé ORYX a été prononcé et extrait la question qui suit."""
    if not _WAKE_RE.search(text):
        return False, ""
    cleaned = _WAKE_RE.sub("", text, count=1).strip(" ,.:;!?-")
    return True, cleaned


def run_voice_loop(
    *,
    always_listen: bool = True,
    base_url: str = "http://localhost:8080",
    rate: int = 1,
    lang: str = "fr-FR",
) -> None:
    """Boucle principale d'écoute et de réponse vocale mains libres sur le PC."""
    api = TerminatAIAPIService()
    conv = api.create_conversation(title="Session Vocale PC (Mains libres)", mode="general")
    conv_id = conv["id"]

    sr_mod: Any = None
    recognizer: Any = None
    mic_available = False
    try:
        import speech_recognition as sr  # type: ignore[import-not-found]

        sr_mod = sr
        recognizer = sr.Recognizer()
        recognizer.pause_threshold = 0.75
        recognizer.non_speaking_duration = 0.45
        recognizer.dynamic_energy_threshold = True
        with sr.Microphone() as source:
            logger.info("Calibration du micro PC (1 seconde de silence)...")
            recognizer.adjust_for_ambient_noise(source, duration=0.8)
        mic_available = True
        logger.info("Moteur micro actif : SpeechRecognition + PyAudio (%s)", lang)
    except Exception as exc:
        logger.info("SpeechRecognition/PyAudio non disponibles (%s) -> bascule sur Windows SAPI natif.", exc)

    if always_listen:
        greeting = "ORYX connecté à votre PC en écoute directe. Parlez, je vous réponds tout de suite."
    else:
        greeting = "ORYX connecté à votre PC en mode mot-clé. Dites ORYX suivi de votre question."
    logger.info("%s (conversation SQLite: %s)", greeting, conv_id)
    speak_windows_fr(greeting, rate=rate)

    active_window_until = 0.0

    while True:
        try:
            heard: str | None = None
            if mic_available and sr_mod is not None and recognizer is not None:
                with sr_mod.Microphone() as source:
                    audio = recognizer.listen(source, timeout=5, phrase_time_limit=12)
                try:
                    heard = recognizer.recognize_google(audio, language=lang)
                except sr_mod.UnknownValueError:
                    heard = None
                except sr_mod.RequestError as req_err:
                    logger.warning("Reconnaissance Google indisponible (%s), essai Windows SAPI.", req_err)
                    heard = _listen_once_windows_sapi(timeout_sec=10)
            else:
                heard = _listen_once_windows_sapi(timeout_sec=10)

            if not heard:
                continue

            text = " ".join(heard.split()).strip()
            if len(text) < 2:
                continue
            logger.info("[VOUS] %s", text)

            low = text.casefold()
            if any(p in low for p in _STOP_PHRASES):
                speak_windows_fr("D'accord, je mets l'écoute vocale en pause. À bientôt.", rate=rate)
                logger.info("Arrêt demandé à la voix.")
                break

            now = time.monotonic()
            in_followup = now < active_window_until
            woke, query = _strip_wake_word(text)

            if not always_listen and not woke and not in_followup:
                logger.info("  -> Ignoré (mode mot-clé actif : commencez par « ORYX » ou relancez sans --wake-word).")
                continue

            if woke and not query:
                # L'utilisateur a juste dit « ORYX » -> on confirme et on ouvre une fenêtre de 30 s
                active_window_until = time.monotonic() + 30.0
                speak_windows_fr("Oui, je vous écoute.", rate=rate)
                continue

            final_query = query if (woke and query) else text
            active_window_until = time.monotonic() + 30.0

            # 1. Actions PC locales non destructives sur liste blanche
            local_act = _detect_local_voice_action(final_query, base_url=base_url)
            if local_act is not None:
                reply_speech = str(local_act.get("message") or "Action exécutée.")
                logger.info("[ORYX Action PC] %s", reply_speech)
                speak_windows_fr(reply_speech, rate=rate)
                continue

            # 2. Réponse complète via le moteur ORYX AI (accès local cyber + PC monitor autorisé)
            logger.info("Recherche & réflexion ORYX en cours...")
            res = api.chat(
                final_query,
                conversation_id=conv_id,
                web_search=True,
                mode="general",
                allow_local_cyber=True,
            )
            assistant_msg = res.get("assistant_message") or {}
            speech = str(assistant_msg.get("speech_text") or assistant_msg.get("content") or "").strip()
            provider = str((assistant_msg.get("metadata") or {}).get("engine_provider") or "ORYX AI")
            logger.info("[ORYX · %s] %s", provider, _clean_for_speech(speech, max_chars=360))
            speak_windows_fr(speech, rate=rate)

        except KeyboardInterrupt:
            logger.info("Arrêt clavier (Ctrl+C).")
            break
        except Exception as exc:
            if sr_mod is not None and isinstance(exc, getattr(sr_mod, "WaitTimeoutError", ())):
                continue
            logger.debug("Cycle écoute ignoré : %s", exc)
            time.sleep(0.3)


def main() -> int:
    parser = argparse.ArgumentParser(description="ORYX AI · Agent Vocal Windows Mains Libres")
    parser.add_argument(
        "--always-listen",
        action="store_true",
        default=True,
        help="Écoute directe continue (actif par défaut).",
    )
    parser.add_argument(
        "--wake-word",
        action="store_true",
        help="Exiger le mot-clé 'ORYX' avant chaque nouvelle question.",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("ORYX_BASE_URL", "http://localhost:8080"),
        help="URL locale du serveur ORYX (défaut: http://localhost:8080).",
    )
    parser.add_argument(
        "--rate",
        type=int,
        default=1,
        help="Vitesse de la voix Windows (-4 à +4, défaut: 1).",
    )
    parser.add_argument(
        "--test-voice",
        action="store_true",
        help="Teste uniquement la voix française Windows puis quitte.",
    )
    args = parser.parse_args()

    if args.test_voice:
        speak_windows_fr(
            "Bonjour, je suis ORYX, votre assistant personnel connecté à votre PC Windows.",
            rate=args.rate,
        )
        return 0

    run_voice_loop(
        always_listen=(not bool(args.wake_word)),
        base_url=args.url,
        rate=args.rate,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
