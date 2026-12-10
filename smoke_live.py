"""Check that Gemini Live accepts this app's setup and answers a text greeting.

    GEMINI_API_KEY=... python smoke_live.py [RETAILER_ID]

Exit codes: 0 audio and a transcript came back, 1 the connection or reply failed,
2 skipped because no API key is set. Uses the same model resolution and session
config as the dashboard, so a pass here means /ws/call can open a call.
"""

import asyncio
import os
import sys

from google import genai

import main
from pre_call import build_pre_call_brief

REPLY_TIMEOUT_SECONDS = 30


async def smoke(retailer_id: str) -> int:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("SKIPPED: set GEMINI_API_KEY (or put it in .env) to run the live check.")
        return 2
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"}).aio
    model = await main.resolve_live_model(client)
    print(f"Model: {model}")
    config = main.session_config(build_pre_call_brief(retailer_id, main.DATABASE_PATH))
    try:
        async with asyncio.timeout(main.GEMINI_CONNECT_SECONDS):
            session_context = client.live.connect(model=model, config=config)
            session = await session_context.__aenter__()
    except Exception as error:
        print(f"FAILED during setup: {type(error).__name__} code={getattr(error, 'code', None)}: "
              f"{getattr(error, 'message', None) or error}")
        print(main.describe_live_failure(error, model))
        return 1
    try:
        # connect() returns only after the server's setupComplete message arrived.
        print(f"Setup complete (session {getattr(session, 'session_id', None)}).")
        await session.send_realtime_input(text="Begin the simulated outbound call with your greeting now.")
        audio_chunks, transcript = 0, []
        async with asyncio.timeout(REPLY_TIMEOUT_SECONDS):
            async for message in session.receive():
                if message.data:
                    audio_chunks += 1
                content = message.server_content
                if content and content.output_transcription and content.output_transcription.text:
                    transcript.append(content.output_transcription.text)
                if content and content.turn_complete:
                    break
    except Exception as error:
        print(f"FAILED while waiting for the reply: {type(error).__name__} code={getattr(error, 'code', None)}")
        print(main.describe_live_failure(error, model))
        return 1
    finally:
        await session_context.__aexit__(None, None, None)
    print(f"Audio chunks: {audio_chunks}")
    print(f"Agent transcript: {''.join(transcript).strip() or '(none)'}")
    return 0 if audio_chunks and transcript else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(smoke(sys.argv[1] if len(sys.argv) > 1 else "R002")))
