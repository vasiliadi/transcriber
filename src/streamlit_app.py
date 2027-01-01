import base64
import ipaddress
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import uuid
from io import BytesIO
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import streamlit as st
from bs4 import BeautifulSoup
from curl_cffi import CurlMime, CurlOpt, requests
from curl_cffi.requests.exceptions import RequestException
from curl_cffi.requests.utils import requote_uri
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from typing import BinaryIO

    from streamlit.runtime.uploaded_file_manager import UploadedFile

RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

# OpenRouter.ai config (LLM post-processing and MAI transcription)
openrouter_api_key = os.environ["OPENROUTER_API_KEY"]
OPENROUTER_API_URL = "https://openrouter.ai/api/v1"
LLM_MODEL = "openai/gpt-6-luna"
REASONING_EFFORT = "high"

# Replicate.com config
replicate_api_token = os.environ["REPLICATE_API_TOKEN"]
REPLICATE_API_URL = "https://api.replicate.com/v1"

# Proxy for YouTube (yt-dlp) downloads only
proxy = os.environ.get("PROXY")
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}
# Podcast episode pages (overcast.fm/+...) are parsed for the audio URL
OVERCAST_HOSTS = {"overcast.fm", "www.overcast.fm"}

# Constants
# Unique per script run, so concurrent sessions never share or delete each
# other's files (Streamlit re-executes this module for every run)
RUN_ID = uuid.uuid4().hex
# Recordings may be sensitive: download() creates this directory accessible only to
# the current user, whatever the permissions of the files inside
AUDIO_DIR = Path(f"audio-{RUN_ID}")
AUDIO_FILE_NAME = str(AUDIO_DIR / "audio.mp3")
CONVERTED_FILE_NAME = str(AUDIO_DIR / "audio.ogg")
WHISPER_DIARIZATION = "thomasmol/whisper-diarization"
MAI = "microsoft/mai-transcribe-2.5"  # served by OpenRouter, not Replicate
# FFmpeg detects the format from the content, not the extension. Allow only
# self-contained formats: a playlist (HLS, concat, ...) can reference local files
FFMPEG_INPUT_FORMATS = (
    "wav,mp3,aiff,aac,ogg,flac,mov,matroska,caf,asf,w64,amr,ac3,eac3,loas,mpegts,avi"
)
MAX_REDIRECTS = 20
# Limits for links: the same size as for uploads, and a total time, redirects
# included. A file of the maximum size needs about 300 KB/s to finish in time
MAX_DOWNLOAD_MB = st.get_option("server.maxUploadSize")
DOWNLOAD_TIMEOUT = 2 * 60 * 60  # seconds
MAX_PAGE_MB = 10  # Overcast episode page
MIN_FREE_DISK_MB = 1024  # shared by all sessions, so checked during the download
FFMPEG_TIMEOUT = 60 * 60  # seconds


class SpeakerMapping(BaseModel):
    # strict structured outputs require "additionalProperties": false on every object
    model_config = ConfigDict(extra="forbid")

    original_speaker: str
    detected_speaker: str


class SpeakerMappings(BaseModel):
    # a structured-output schema must be an object at the top level, not an array
    model_config = ConfigDict(extra="forbid")

    speakers: list[SpeakerMapping]


# Initialization
DEFAULTS = {
    "mode": "YouTube, Overcast or audio file link",
    "language": None,
    "model_name": MAI,
    "post_processing": False,
    "diarization": True,
    "speaker_identification": False,
    "raw_json": False,
    "raw_output": None,
}
# Streamlit deletes the key of a widget not rendered in a run; re-assigning every
# key each run keeps the user's choice and seeds missing defaults.
for key, value in DEFAULTS.items():
    st.session_state[key] = st.session_state.get(key, value)


# Functions
def resolve_public_host(url: str) -> str:
    # returns a curl RESOLVE entry that pins the connection to the checked addresses,
    # so a second DNS lookup can't return an internal one
    parsed_url = urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        msg = "Only http and https links are supported"
        raise ValueError(msg)
    port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    addresses = {
        str(info[4][0])
        for info in socket.getaddrinfo(
            unquote(parsed_url.hostname),
            port,
            type=socket.SOCK_STREAM,
        )
    }
    if not all(ipaddress.ip_address(address).is_global for address in addresses):
        msg = "Links to internal addresses are not allowed"
        raise ValueError(msg)
    pinned = ",".join(f"[{a}]" if ":" in a else a for a in sorted(addresses))
    return f"*:{port}:{pinned}"


def check_download(size: int, max_mb: int) -> None:
    if size > max_mb * 1024 * 1024:
        msg = f"The file is larger than {max_mb} MB"
        raise ValueError(msg)
    if shutil.disk_usage(AUDIO_DIR).free < MIN_FREE_DISK_MB * 1024 * 1024:
        msg = "Not enough free disk space on the server"
        raise ValueError(msg)


def fetch(url: str, file: BinaryIO, max_mb: int, timeout: int) -> None:
    def write(chunk: bytes) -> int:
        # count the received bytes: Content-Length may be missing, wrong, or the
        # compressed size
        check_download(file.tell() + len(chunk), max_mb)
        return file.write(chunk)

    if "://" not in url:
        url = f"http://{url}"
    deadline = time.monotonic() + timeout
    # trust_env=False: a proxy would resolve the host itself, bypassing RESOLVE
    with requests.Session(trust_env=False) as session:
        # redirects are followed by hand, so that every hop is checked
        for _ in range(MAX_REDIRECTS + 1):
            url = requote_uri(url)
            session.curl_options = {
                CurlOpt.RESOLVE: [resolve_public_host(url)],
                # give up on a transfer that stalls for 2 minutes
                CurlOpt.LOW_SPEED_LIMIT: 1,
                CurlOpt.LOW_SPEED_TIME: 120,
            }
            # drop the body of the previous redirect
            file.seek(0)
            file.truncate()
            response = session.get(
                url,
                impersonate="chrome",
                verify=True,
                # never 0, which means no timeout
                timeout=max(deadline - time.monotonic(), 0.001),
                allow_redirects=False,
                # called by curl for each chunk, so nothing piles up in memory
                content_callback=write,
            )
            if not response.is_redirect:
                break
            url = urljoin(url, response.headers["location"])
        else:
            msg = "Too many redirects"
            raise ValueError(msg)
    response.raise_for_status()


def download_youtube(url: str) -> None:
    # a separate process can be killed at any moment, whatever yt-dlp is doing
    command = [
        sys.executable,
        "-X",
        "utf8",  # read stdin as UTF-8, whatever the locale
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--config-locations",
        "-",  # stdin
        "--no-warnings",
        "--format",
        "worstaudio",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--match-filters",
        "!is_live & !playlist_id",
        # no FFmpeg here: compress_audio() reads the original format
        "--fixup",
        "never",
        "--no-part",
        "--output",
        AUDIO_FILE_NAME,
    ]
    # user input stays off the command line, and the proxy, which may contain a
    # password, out of the process list. The URL can't be read as an option: it has
    # a YouTube hostname (see download()), so it never starts with "-"
    config = shlex.quote(url)
    if proxy:
        config += f" --proxy {shlex.quote(proxy)}"
    audio_file = Path(AUDIO_FILE_NAME)
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    ) as process:
        try:
            while True:
                try:
                    _, errors = process.communicate(config, timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    config = None  # already sent
                    size = audio_file.stat().st_size if audio_file.exists() else 0
                    check_download(size, MAX_DOWNLOAD_MB)
                    if time.monotonic() > deadline:
                        msg = "The download takes too long"
                        raise ValueError(msg) from None
        finally:
            process.kill()  # does nothing if it has already finished
    if process.returncode != 0:
        # the last line is the error itself
        raise RuntimeError(errors.strip().rpartition("\n")[2])
    if not audio_file.exists():  # skipped by --match-filters
        msg = "Playlists and live streams are not supported"
        raise ValueError(msg)
    # it may have finished between two checks
    check_download(audio_file.stat().st_size, MAX_DOWNLOAD_MB)


def download(url: Any) -> None:
    AUDIO_DIR.mkdir(mode=0o700)
    with st.spinner("Uploading the file to the server..."):
        if st.session_state.mode == "Uploaded file":
            with Path(AUDIO_FILE_NAME).open("wb") as f:
                f.write(url.getbuffer())
        elif st.session_state.mode == "YouTube, Overcast or audio file link":
            if urlparse(url).hostname in YOUTUBE_HOSTS:
                download_youtube(url)
            else:
                parsed_url = urlparse(url)
                is_overcast_episode = parsed_url.hostname in OVERCAST_HOSTS
                if (
                    is_overcast_episode and not parsed_url.path.startswith("/+")
                ) or parsed_url.hostname in {"castro.fm", "www.castro.fm"}:
                    st.error(
                        "Paste an Overcast episode link (overcast.fm/+…)",
                        icon="🚨",
                    )
                    st.stop()
                if is_overcast_episode:
                    content = BytesIO()
                    fetch(url, content, MAX_PAGE_MB, timeout=120)
                    page = BeautifulSoup(content.getvalue(), "html.parser")
                    source = page.select_one("audio#audioplayer source[src]")
                    src = source.get("src") if source is not None else None
                    if not isinstance(src, str) or not src.strip():
                        st.error(
                            "Could not extract audio URL from overcast.fm page",
                            icon="🚨",
                        )
                        st.stop()
                    # drop the player's "#t=0" start-time fragment
                    url = urldefrag(urljoin(url, src.strip())).url
                with Path(AUDIO_FILE_NAME).open("wb") as f:
                    fetch(url, f, MAX_DOWNLOAD_MB, timeout=DOWNLOAD_TIMEOUT)


def compress_audio() -> None:
    try:
        subprocess.run(
            [
                "ffmpeg",  # /usr/bin/ffmpeg
                "-y",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                FFMPEG_INPUT_FORMATS,
                "-i",
                AUDIO_FILE_NAME,
                "-vn",
                "-ac",
                "1",
                "-c:a",
                "libopus",
                "-b:a",
                "16k",
                CONVERTED_FILE_NAME,
            ],
            check=True,
            timeout=FFMPEG_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        st.error("The audio takes too long to compress", icon="🚨")
        st.stop()
    except subprocess.CalledProcessError:
        st.error("Check uploaded file 👀", icon="🚨")
        st.stop()


@st.cache_data(show_spinner=False)
def correct_transcription(
    transcription: str,
    post_processing: bool = st.session_state.post_processing,
) -> str:
    if post_processing:
        prompt = f"Correct any spelling discrepancies in the transcribed text. Split text by speaker. Only add necessary punctuation such as periods, commas, and capitalization, and use only the context provided: <transcribed_text>{transcription}</transcribed_text>"
        response = complete(prompt)
        if response:
            return response
    return transcription


def api_request(
    method: Literal["GET", "POST"],
    url: str,
    token: str,
    attempts: int,
    timeout: int = 120,
    **kwargs: Any,
) -> Any:
    for attempt in range(1, attempts + 1):
        delay = 2 ** (attempt - 1)
        try:
            response = requests.request(
                method,
                url,
                headers={"Authorization": f"Bearer {token}"},
                verify=True,
                timeout=timeout,
                **kwargs,
            )
        except RequestException:  # connection errors and timeouts
            if attempt == attempts:
                raise
        else:
            if response.status_code not in RETRYABLE_STATUSES or attempt == attempts:
                response.raise_for_status()
                return response.json()
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None and retry_after.isdigit():
                delay = int(retry_after)
        time.sleep(delay)
    return None  # unreachable: the last attempt returns or raises


def replicate_request(
    method: Literal["GET", "POST"],
    path: str,
    **kwargs: Any,
) -> Any:
    # Only GET is retried: a retried POST could create (and bill) a duplicate prediction
    return api_request(
        method,
        f"{REPLICATE_API_URL}/{path}",
        replicate_api_token,
        attempts=5 if method == "GET" else 1,
        **kwargs,
    )


def openrouter_request(path: str, payload: dict[str, Any], attempts: int) -> Any:
    return api_request(
        "POST",
        f"{OPENROUTER_API_URL}/{path}",
        openrouter_api_key,
        attempts=attempts,
        timeout=600,  # reasoning and long transcriptions take a while
        json=payload,
    )


def complete(
    prompt: str,
    system: str | None = None,
    response_format: dict[str, Any] | None = None,
) -> str | None:
    messages = [{"role": "user", "content": prompt}]
    if system is not None:
        messages.insert(0, {"role": "system", "content": system})
    payload: dict[str, Any] = {
        "model": LLM_MODEL,
        "messages": messages,
        "reasoning": {"effort": REASONING_EFFORT, "exclude": True},
    }
    if response_format is not None:
        payload["response_format"] = response_format
    # retried: a repeated chat completion costs a few tokens at most
    response = openrouter_request("chat/completions", payload, attempts=5)
    return response["choices"][0]["message"].get("content")


def upload_file(audio_file_name: str) -> str:
    multipart = CurlMime()
    multipart.addpart(
        name="content",
        content_type="audio/ogg",
        filename=Path(audio_file_name).name,
        local_path=audio_file_name,
    )
    try:
        return replicate_request("POST", "files", multipart=multipart)["urls"]["get"]
    finally:
        multipart.close()


def get_latest_model_version(model_name: str) -> str:
    return replicate_request("GET", f"models/{model_name}")["latest_version"]["id"]


def run_prediction(model_name: str, model_input: dict[str, Any]) -> Any:
    prediction = replicate_request(
        "POST",
        "predictions",
        json={
            "version": get_latest_model_version(model_name),
            "input": model_input,
        },
    )
    while prediction["status"] in {"starting", "processing"}:
        time.sleep(10)
        prediction = replicate_request("GET", f"predictions/{prediction['id']}")
    if prediction["status"] != "succeeded":
        msg = f"Prediction {prediction['status']}: {prediction.get('error')}"
        raise RuntimeError(msg)
    st.session_state.raw_output = prediction["output"]
    return prediction["output"]


def count_speakers(segments: list[dict[str, Any]]) -> int:
    # never 0, which would render the segments as plain text
    return max(1, len({s["speaker"] for s in segments}))


def merge_speaker_chunks(
    chunks: list[tuple[float, float | None, str, str]],
) -> list[dict[str, Any]]:
    # merge consecutive (start, end, speaker, text) chunks of the same speaker
    # separated by at most 2 seconds
    output: list[dict[str, Any]] = []
    prev_end: float | None = None
    for start, end, speaker, text in chunks:
        if (
            output
            and speaker == output[-1]["speaker"]
            and prev_end is not None
            and start - prev_end <= 2  # noqa: PLR2004
        ):
            output[-1]["end"] = str(end)
            output[-1]["text"] += " " + text
        else:
            output.append(
                {
                    "start": str(start),
                    "end": str(end),
                    "speaker": speaker,
                    "text": text,
                },
            )
        prev_end = end
    return output


def process_diarization_for_mai(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # OpenRouter puts the speaker on each word; label it like pyannote does
    # ("SPEAKER_00"), which identify_speakers() expects
    return merge_speaker_chunks(
        [
            (
                word["start"],
                word["end"],
                f"SPEAKER_{word['speaker']:02d}",
                word["word"],
            )
            for word in words
            if word.get("type", "word") == "word"
        ],
    )


def process_whisper_diarization() -> Any:
    return run_prediction(
        WHISPER_DIARIZATION,
        {
            "file": upload_file(CONVERTED_FILE_NAME),
            "transcript_output_format": "segments_only",
        },
    )


def process_mai(
    diarization: bool = st.session_state.diarization,
    post_processing: bool = st.session_state.post_processing,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": MAI,
        # base64 JSON has no 25 MB limit, unlike a multipart upload
        "input_audio": {
            "data": base64.b64encode(Path(CONVERTED_FILE_NAME).read_bytes()).decode(),
            "format": "ogg",
        },
    }
    if diarization:
        payload |= {"diarize": True, "response_format": "verbose_json"}
    # not retried: a timeout may hide a finished (and billed) transcription
    transcription = openrouter_request("audio/transcriptions", payload, attempts=1)
    st.session_state.raw_output = transcription
    words = transcription.get("words") or []
    if not diarization or not any("speaker" in word for word in words):
        return {
            "num_speakers": 0,
            "segments": correct_transcription(
                transcription["text"],
                post_processing=post_processing,
            ),
        }
    segments = process_diarization_for_mai(words)
    return {"num_speakers": count_speakers(segments), "segments": segments}


TRANSCRIBERS = {
    WHISPER_DIARIZATION: process_whisper_diarization,
    MAI: process_mai,
}


def transcribe() -> dict[str, Any]:
    return TRANSCRIBERS[st.session_state.model_name]()


@st.cache_data(show_spinner=False)
def translate(
    text: str,
    target_language: str | None = st.session_state.language,
) -> str:
    if target_language is None:
        return text
    prompt = f"Translate input text to {target_language}. Return only translated text: <input_text>{text}</input_text>"
    translation = complete(
        prompt,
        system=dedent("""
                You are a language model specializing in accurate, context-sensitive translations.
                Translate each text with precise meaning and maintain the original tone and style.
                Adapt idioms, cultural references, and metaphors for naturalness in the target language.
                Avoid literal translations unless they are essential.
                When terms have multiple meanings, use the context to select the best fit.
                Do not translate proper nouns or technical terms unless widely recognized equivalents exist.
                Ensure consistent terminology, especially for technical or specialized language.
                Use polite, respectful language, adjusting formality as appropriate for the text type (e.g., legal, business, casual).
                I want you to only reply the translation, do not write notes or explanations.
                """).strip(),
    )
    return translation or text


@st.cache_data(show_spinner=False)
def identify_speakers(transcription: dict[str, Any]) -> dict[str, str]:
    prompt = (
        f'Identify speaker names from context and map each "SPEAKER_XX" label to the identified name in this json <transcribed_json>{transcription}</transcribed_json>. '
        'If a speaker cannot be identified, return their original label as the detected name (e.g. original_speaker="SPEAKER_00", detected_speaker="SPEAKER_00"). '
        "Return one entry per unique speaker."
    )
    names = complete(
        prompt,
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "speaker_mappings",
                "strict": True,
                "schema": SpeakerMappings.model_json_schema(),
            },
        },
    )
    parsed = SpeakerMappings.model_validate_json(names).speakers if names else []
    if not parsed:
        st.error("Can't identify speakers 🙈", icon="🚨")
        st.stop()
    return {m.original_speaker: m.detected_speaker for m in parsed}


def convert_to_minutes(seconds: float | str) -> str:
    minutes, seconds = divmod(float(seconds), 60)
    return f"{int(minutes)}:{int(seconds):02d}"


def clean_up() -> None:
    if not AUDIO_DIR.is_dir():  # nothing was downloaded
        return
    try:
        shutil.rmtree(AUDIO_DIR)
    except OSError as e:
        st.error(f"Could not delete the audio files in {AUDIO_DIR}: {e}", icon="🚨")


def process_transcription() -> None:
    with st.spinner("Compressing file..."):
        compress_audio()
    st.audio(CONVERTED_FILE_NAME)
    with st.spinner("Transcribing..."):
        transcription = transcribe()
        if transcription["num_speakers"] == 1:
            for segment in transcription["segments"]:
                text = str(segment["text"]).replace("$", r"\$")
                st.markdown(
                    f"**{convert_to_minutes(segment['start'])}:** {translate(text)}",
                )
        elif transcription["num_speakers"] == 0:  # plain text
            st.markdown(translate(transcription["segments"]).replace("$", r"\$"))
        else:
            names = (
                identify_speakers(transcription)
                if st.session_state.speaker_identification
                else {}
            )
            for segment in transcription["segments"]:
                text = str(segment["text"]).replace("$", r"\$")
                st.markdown(
                    f"**{convert_to_minutes(segment['start'])} - {names.get(segment['speaker'], segment['speaker'])}:** {translate(text)}",
                )
        if st.session_state.raw_json:
            data = json.dumps(st.session_state.raw_output)
            st.download_button(
                label="Download JSON",
                data=data,
                file_name="data.json",
                mime="application/json",
            )


# Frontend
st.set_page_config(page_title="Transcriber")
st.title("Transcribe & Translate Audio Files")

st.radio(
    label="Choose what to transcribe:",
    options=["Uploaded file", "YouTube, Overcast or audio file link"],
    key="mode",
)

data_input: UploadedFile | str | None = None
if st.session_state.mode == "Uploaded file":
    data_input = st.file_uploader(
        "Choose a file:",
        # https://cloud.google.com/vertex-ai/generative-ai/docs/multimodal/audio-understanding#audio-requirements
        type=["wav", "mp3", "aiff", "aac", "ogg", "flac", "m4a", "mp4", "mov"],
    )
if st.session_state.mode == "YouTube, Overcast or audio file link":
    data_input = st.text_input(
        label="Enter a YouTube URL, Overcast episode link (overcast.fm/+…) or audio link:",
        placeholder="https://traffic.megaphone.fm/GLD4878952581.mp3",
    )

target_language = st.selectbox(
    label="If you choose to translate, content will be returned translated.",
    options=["English", "Ukrainian", "Spanish", "French", "German", "Russian"],
    index=None,
    placeholder="Select the target language if you need translation, or skip it if you don't",
    label_visibility="collapsed",
    key="language",
)

advanced = st.toggle("Advanced settings")

if advanced:
    st.text("Model settings")
    col1_model_selection, col2_model_settings = st.columns(2)
    with col1_model_selection:
        st.radio(
            label="Select option",
            label_visibility="collapsed",
            options=[WHISPER_DIARIZATION, MAI],
            captions=[
                "best for dialogs",
                "best overall",
            ],
            key="model_name",
            horizontal=False,
        )
    with col2_model_settings:
        if st.session_state.model_name == WHISPER_DIARIZATION:
            st.checkbox(
                "Enable speaker identification",
                key="speaker_identification",
            )
        if st.session_state.model_name == MAI:
            if st.session_state.diarization:
                st.session_state.post_processing = False
            else:
                st.session_state.speaker_identification = False
            st.checkbox("Enable diarization", key="diarization")
            st.checkbox(
                "Enable speaker identification",
                disabled=not st.session_state.diarization,
                key="speaker_identification",
            )
            st.checkbox(
                "Enable post-processing",
                disabled=st.session_state.diarization,
                key="post_processing",
            )

    st.checkbox("Enable Raw JSON download", key="raw_json")
    st.divider()

    if st.button("Clear Cache", type="primary"):
        st.cache_data.clear()
        st.success("Cache cleared.")
    st.divider()

go = st.button("Go")

# Data processing
if go:
    try:
        if st.session_state.mode == "Uploaded file" and data_input is None:
            st.error("Upload an audio file.", icon="🚨")
        elif (
            st.session_state.mode == "YouTube, Overcast or audio file link"
            and isinstance(data_input, str)
            and not data_input.strip()
        ):
            st.error("Enter an audio file link.", icon="🚨")
        else:
            download(url=data_input)
            process_transcription()
    except Exception as e:
        st.error("Repeat attempt! An error has occurred.", icon="🚨")
        st.write(e)
    finally:
        clean_up()
