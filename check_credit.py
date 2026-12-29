"""
Warns the owner by email, before the Monday generation, if the Anthropic API
cannot be used (typically: credit exhausted). Sends nothing to subscribers.

  python check_credit.py                      probe the API, email only on failure
  python check_credit.py --generation-failed  email that today's generation failed
"""
import html
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

OWNER = "vincenzolate95l@gmail.com"
PROBE_MODEL = "claude-haiku-4-5"


def email_owner(subject: str, body: str) -> None:
    import resend

    resend.api_key = os.environ["RESEND_API_KEY"]
    resend.Emails.send({
        "from": os.getenv("RESEND_FROM") or "NeuroDigest <digest@neuro-digest.com>",
        "to": OWNER,
        "subject": subject,
        "html": f"<p>{html.escape(body)}</p>",
    })


def probe() -> str | None:
    """Return None if a one-token API call works, otherwise the error text."""
    try:
        import anthropic

        anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"]).messages.create(
            model=PROBE_MODEL, max_tokens=1, messages=[{"role": "user", "content": "ok"}]
        )
        return None
    except Exception as e:
        return str(e)


def main() -> None:
    if "--generation-failed" in sys.argv:
        email_owner(
            "⚠️ NeuroDigest: un'esecuzione della preview è fallita",
            "Se oggi non hai ricevuto la preview, la newsletter non è stata generata. Controlla il "
            "credito su console.anthropic.com (Billing) e il log su GitHub Actions.",
        )
        print("Failure alert sent to the owner.")
        return

    error = probe()
    if error is None:
        print("API usable: no alert.")
        return
    email_owner(
        "⚠️ NeuroDigest: ricarica il credito API prima di lunedì",
        "Il controllo dell'API Anthropic è fallito, quindi la newsletter di lunedì non verrebbe "
        f"generata. Ricarica su console.anthropic.com (Billing). Errore: {error[:300]}",
    )
    sys.exit("API not usable: alert sent to the owner.")


if __name__ == "__main__":
    main()
