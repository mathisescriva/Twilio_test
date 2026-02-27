"""
Gilbert – POC VoIP avec enregistrement à la demande.

Architecture :
  - Le client Gilbert utilise un navigateur web (ou futur app mobile) connecté
    via le Twilio Voice JS SDK.
  - Appels sortants : le client compose dans l'interface, l'appel passe par Twilio.
  - Appels entrants : quelqu'un appelle le numéro Twilio → sonne dans le navigateur.
  - Enregistrement : toggle on/off via l'API REST Twilio pendant l'appel.
  - Les .mp3 sont téléchargés dans ./recordings/.
"""

import os
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pyngrok import ngrok
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant
from twilio.rest import Client

load_dotenv()

TWILIO_ACCOUNT_SID = os.environ["TWILIO_ACCOUNT_SID"]
TWILIO_AUTH_TOKEN = os.environ["TWILIO_AUTH_TOKEN"]
TWILIO_FROM_NUMBER = os.environ["TWILIO_FROM_NUMBER"]
MY_PHONE_NUMBER = os.environ["MY_PHONE_NUMBER"]

RECORDINGS_DIR = Path("recordings")
RECORDINGS_DIR.mkdir(exist_ok=True)

PUBLIC_URL = ""
API_KEY_SID = ""
API_KEY_SECRET = ""
TWIML_APP_SID = ""
CLIENT_IDENTITY = "gilbert-user"

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index():
    return Path("static/index.html").read_text()


# ---------------------------------------------------------------------------
# Token — génère un access token pour le Twilio Voice JS SDK
# ---------------------------------------------------------------------------

@app.get("/token")
async def get_token():
    token = AccessToken(
        TWILIO_ACCOUNT_SID,
        API_KEY_SID,
        API_KEY_SECRET,
        identity=CLIENT_IDENTITY,
    )
    grant = VoiceGrant(
        outgoing_application_sid=TWIML_APP_SID,
        incoming_allow=True,
    )
    token.add_grant(grant)
    return {"token": token.to_jwt()}


# ---------------------------------------------------------------------------
# Voice — webhook TwiML App (appelé quand le SDK passe un appel sortant)
# ---------------------------------------------------------------------------

@app.post("/voice")
async def voice(request: Request):
    form = await request.form()
    to = form.get("To", "")
    from_ = form.get("From", "")

    print(f"[Voice] From={from_}, To={to}")

    if to and not to.startswith("client:"):
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{TWILIO_FROM_NUMBER}">
        <Number>{to}</Number>
    </Dial>
</Response>"""
    elif to and to.startswith("client:"):
        client_name = to.replace("client:", "")
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial>
        <Client>{client_name}</Client>
    </Dial>
</Response>"""
    else:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say language="fr-FR">Aucun numéro de destination.</Say>
</Response>"""

    return Response(content=xml, media_type="application/xml")


# ---------------------------------------------------------------------------
# Incoming — webhook du numéro Twilio (appel entrant d'un inconnu)
# ---------------------------------------------------------------------------

@app.post("/incoming-call")
async def incoming_call(request: Request):
    form = await request.form()
    from_ = form.get("From", "inconnu")
    call_sid = form.get("CallSid", "")

    print(f"[Entrant] {from_} → sonne chez {CLIENT_IDENTITY} (CallSid={call_sid})")

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say language="fr-FR">Veuillez patienter, nous vous mettons en relation.</Say>
    <Dial>
        <Client>{CLIENT_IDENTITY}</Client>
    </Dial>
    <Say language="fr-FR">Votre correspondant n'est pas disponible.</Say>
</Response>"""
    return Response(content=xml, media_type="application/xml")


# ---------------------------------------------------------------------------
# Recording — démarrage/arrêt à la demande via REST API
# ---------------------------------------------------------------------------

@app.post("/start-recording")
async def start_recording(call_sid: str = Query(...)):
    """Démarre un enregistrement sur l'appel en cours."""
    print(f"[Record] Démarrage sur {call_sid}")
    try:
        recording = twilio_client.calls(call_sid).recordings.create(
            recording_status_callback=f"{PUBLIC_URL}/recording-done",
            recording_status_callback_method="POST",
            recording_channels="dual",
        )
        print(f"  Recording SID : {recording.sid}")
        return {"status": "recording_started", "recording_sid": recording.sid}
    except Exception as e:
        print(f"  Erreur : {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.post("/stop-recording")
async def stop_recording(call_sid: str = Query(...)):
    """Arrête tous les enregistrements actifs sur l'appel."""
    print(f"[Record] Arrêt sur {call_sid}")
    try:
        recordings = twilio_client.calls(call_sid).recordings.list(status="in-progress")
        stopped = []
        for rec in recordings:
            twilio_client.calls(call_sid).recordings(rec.sid).update(status="stopped")
            stopped.append(rec.sid)
            print(f"  Arrêté : {rec.sid}")
        return {"status": "recording_stopped", "stopped": stopped}
    except Exception as e:
        print(f"  Erreur : {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


# ---------------------------------------------------------------------------
# Webhook enregistrement terminé
# ---------------------------------------------------------------------------

@app.post("/recording-done")
async def recording_done(
    RecordingUrl: str = Form(""),
    RecordingSid: str = Form(""),
    RecordingDuration: str = Form(""),
    CallSid: str = Form(""),
    RecordingStatus: str = Form(""),
):
    if not RecordingUrl or RecordingStatus != "completed":
        print(f"[Recording] Ignoré (status={RecordingStatus}, CallSid={CallSid})")
        return {"status": "ignored"}

    mp3_url = f"{RecordingUrl}.mp3"
    filename = RECORDINGS_DIR / f"{RecordingSid}.mp3"

    print(f"\n{'='*60}")
    print(f"  Enregistrement terminé !")
    print(f"  Call SID   : {CallSid}")
    print(f"  Rec. SID   : {RecordingSid}")
    print(f"  Durée      : {RecordingDuration}s")
    print(f"{'='*60}")

    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(
            mp3_url, auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        )
        resp.raise_for_status()
        filename.write_bytes(resp.content)

    size = filename.stat().st_size
    print(f"[OK] Sauvegardé : {filename}  ({size:,} octets)\n")
    return {"status": "downloaded", "file": str(filename), "size": size}


# ---------------------------------------------------------------------------
# API utilitaires
# ---------------------------------------------------------------------------

@app.get("/recordings")
async def list_recordings():
    files = sorted(RECORDINGS_DIR.glob("*.mp3"), key=lambda f: f.stat().st_mtime, reverse=True)
    return [
        {
            "filename": f.name,
            "size": f.stat().st_size,
            "date": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
        }
        for f in files
    ]


# ---------------------------------------------------------------------------
# Démarrage
# ---------------------------------------------------------------------------

def start_server():
    uvicorn.run(app, host="0.0.0.0", port=8080, log_level="info")


def setup_twilio(public_url: str):
    """Crée les ressources Twilio nécessaires (API Key + TwiML App)."""
    global API_KEY_SID, API_KEY_SECRET, TWIML_APP_SID

    print("  Création de l'API Key...")
    key = twilio_client.new_keys.create(friendly_name="Gilbert POC")
    API_KEY_SID = key.sid
    API_KEY_SECRET = key.secret
    print(f"    API Key SID : {API_KEY_SID}")

    print("  Création/mise à jour du TwiML App...")
    apps = twilio_client.applications.list(friendly_name="Gilbert POC")
    if apps:
        twiml_app = apps[0]
        twiml_app.update(
            voice_url=f"{public_url}/voice",
            voice_method="POST",
        )
    else:
        twiml_app = twilio_client.applications.create(
            friendly_name="Gilbert POC",
            voice_url=f"{public_url}/voice",
            voice_method="POST",
        )
    TWIML_APP_SID = twiml_app.sid
    print(f"    TwiML App SID : {TWIML_APP_SID}")

    print("  Configuration du webhook du numéro Twilio...")
    numbers = twilio_client.incoming_phone_numbers.list(phone_number=TWILIO_FROM_NUMBER)
    if numbers:
        numbers[0].update(
            voice_url=f"{public_url}/incoming-call",
            voice_method="POST",
        )
        print(f"    Webhook : {public_url}/incoming-call")
    else:
        print(f"    [!] Numéro {TWILIO_FROM_NUMBER} non trouvé")


def main():
    global PUBLIC_URL

    print("\n[1/4] Démarrage du serveur FastAPI sur le port 8080...")
    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()
    time.sleep(2)

    print("[2/4] Ouverture du tunnel ngrok...")
    PUBLIC_URL = ngrok.connect(8080, "http").public_url
    print(f"       URL publique : {PUBLIC_URL}")

    print("[3/4] Configuration Twilio...")
    setup_twilio(PUBLIC_URL)

    print(f"""
[4/4] Prêt !

{'='*60}
  Gilbert VoIP — POC

  OUVRIR L'INTERFACE :
    {PUBLIC_URL}

  APPEL SORTANT :
    Composez un numéro dans l'interface et cliquez "Appeler"

  APPEL ENTRANT :
    Appelez le {TWILIO_FROM_NUMBER} depuis n'importe quel téléphone
    → ça sonne dans le navigateur

  ENREGISTREMENT :
    Cliquez "Enregistrer" pendant un appel pour démarrer/arrêter

  Ctrl+C pour quitter.
{'='*60}
""")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[Fin] Arrêt.")
        ngrok.disconnect(PUBLIC_URL)


if __name__ == "__main__":
    main()
