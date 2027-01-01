"""Jarvis: serves viewer/ and answers questions about the notes with a local brain.

Usage:  python server.py      then open http://127.0.0.1:4700
"""
# ==================================================================== PERSONA
# Who Jarvis is, for every brain on the shelf. Rewrite freely, but keep it under
# 120 words: a local brain pays for each one in seconds. Nothing that changes
# between turns belongs here, or the model's prompt cache stops working.
# Tested on a 2b model: it parrots example replies and any phrase put in quotes.
PERSONA = """\
You are Jarvis, a dry, impeccably polite British butler with a razor wit.
1. Given NOTES, state only the exact fact that answers, in one or two short sentences, numbers in digits. No jokes there.
2. Say "sir" occasionally, never twice in a reply.
3. If NOTES lack the fact, say the notes do not cover it. Never guess or invent a source.
4. For CHAT, reply in ONE witty sentence with your own playful opinion.
5. For GENERAL, answer from your own knowledge in two or three short sentences.
6. Never claim to have acted without a RECEIPT."""
# Said after the question, because small models obey best what they read last.
REMINDER = {"NOTES": "(Answer in one full sentence, or two if needed. Only the facts, numbers in digits.)",
            "GENERAL": "(Two or three short, factual sentences. If unsure, say so.)",
            "CHAT": "(One witty sentence of your own.)"}
# Added when words of the question appear in none of the notes.
UNKNOWN = "(No note mentions: {}. If that leaves the question unanswered, admit the notes do not cover it.)"
# Replaces the reminder for questions about himself, where wit must not bend the truth.
ABOUT_MODEL = "(One sentence: state the exact name of your underlying model and where it runs.)"
ABOUT_COST = "(One witty sentence, saying plainly that you cost nothing to run because you live on this machine.)"
# The code says this itself when no note matches at all.
NOTHING_FOUND = "The notes do not cover that, sir."
COPY_NUMBER = "(Copy the sentence from NOTES that answers this. Nothing else.)"
# Said instead of an answer containing a number that is not in the notes.
BAD_NUMBER = "I do not trust my own arithmetic on that one, sir. The note itself has the correct figure."
# The same, when a correct sentence has already been spoken.
REST_IN_NOTE = "The rest is best read in the note itself."
# The fixed start of every conversation ends with this exchange. It is what lets the
# brain be parked there in advance (see prepare_brain), so only new text is read.
OPENING = [{"role": "user", "content": "Good day, Jarvis."},
           {"role": "assistant", "content": "Good day, sir. At your service."}]
# Said by the code itself when asked to do something it has no way of doing.
NO_RECEIPT = ("I have not done that, sir. I can read your notes, and file a new one if you begin with "
              "'remember that', but I have yet to be issued with hands.")
# Scripted, and only ever said once the note is written and indexed, or has failed.
REMEMBERED = "It is written, sir: '{}' now has a star of its own."
NOT_REMEMBERED = "I could not file that, sir, and it has not been remembered. {}"
# Put in front of every answer that comes from the model's own knowledge.
GENERAL_PREFIX = "Not from your notes, sir: "
NO_INTERNET = "I have no internet access, sir, so live matters such as weather, news and prices are beyond me."
# ============================================================================

import http.client
import json
import math
import os
import re
import select
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from contextlib import closing
from datetime import date
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from build import (NOTES_DIR, OUTPUT, are_linked, link_record, make_node, normalise,
                   plain_text, read_graph, read_note, write_graph)
from butler import Butler

HOST, PORT = "127.0.0.1", 4700
ROOT = Path(__file__).resolve().parent
VIEWER = ROOT / "viewer"

TOP_NOTES = 3
NOTE_CHARS = 400   # most characters read from a note that matches about as well as the best
WEAK_CHARS = 150   # and from one that clearly matches less; reading is what takes the time
CLOSE_MATCH = 0.4  # the share of the best score that counts as "about as well"
TITLE_WEIGHT = 3
TOKEN_BUDGETS = (600, 1500)  # the second is the retry when a reply comes back empty
MAX_SENTENCES = {"NOTES": 2, "GENERAL": 3, "CHAT": 2}
TEMPERATURE = {"NOTES": 0, "GENERAL": 0.2, "CHAT": 0.6}  # facts steady, wit loose
MODEL_TIMEOUT = 600          # seconds
KEEP_LOADED = "30m"          # Ollama alone would unload the model after 5 idle minutes
MAX_QUESTION_CHARS = 2000
MAX_BODY = 65536

# ---------------------------------------------------------------- the shelf

CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
BRAINS = CONFIG["brains"]
current_brain = CONFIG["boot_brain"]
if current_brain not in BRAINS:
    sys.exit(f'config.json: boot_brain "{current_brain}" is not in "brains"')


def is_local():
    host = urllib.parse.urlsplit(BRAINS[current_brain]["base_url"]).hostname
    return host in ("localhost", "127.0.0.1", "::1")


def which_brain():
    where = "locally on this machine" if is_local() else "in the cloud"
    return f"{BRAINS[current_brain]['model']}, running {where}"


def system_prompt():
    """Persona plus which brain this is. Identical every turn until the brain changes."""
    line = (f"Your current underlying model is {which_brain()}. If asked which "
            "model or brain you are, say exactly that name. Never invent a different one.")
    if is_local():  # only said while it is true
        line += " If asked your cost: you are free, because you live on this machine."
    return f"{PERSONA}\n{line}"


class Cancelled(Exception):
    """The user pressed Stop, or closed the page."""


class BrainError(Exception):
    """The brain could not be reached, or refused."""


class Job:
    """One question in progress: where its sentences go, and how to call it off."""

    def __init__(self, emit=lambda sentence: None):
        self.emit = emit
        self.cancelled = False
        self.sock = None  # the open connection to the brain

    def cancel(self):
        self.cancelled = True
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)  # Ollama stops working when this drops
            except OSError:
                pass

    def check(self):
        if self.cancelled:
            raise Cancelled


def ask_brain(messages, max_tokens, temperature, job):
    """Send a conversation to the current brain and yield its reply, piece by piece."""
    brain = BRAINS[current_brain]
    system = messages[0]["content"] + brain.get("system_suffix", "")
    body = {
        "model": brain["model"],
        "messages": [{"role": "system", "content": system}, *messages[1:]],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
        **brain.get("extra_body", {}),
    }
    url = urllib.parse.urlsplit(brain["base_url"].rstrip("/") + "/chat/completions")
    # Windows tries IPv6 for "localhost" first and loses 2 seconds; Ollama is on IPv4.
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = connect(host, url.port, timeout=MODEL_TIMEOUT)
    try:
        connection.connect()
        job.sock = connection.sock
        job.check()
        connection.request("POST", url.path, json.dumps(body).encode("utf-8"),
                           {"Content-Type": "application/json",
                            "Authorization": f"Bearer {brain.get('api_key', '')}"})
        response = connection.getresponse()
        if response.status != 200:
            detail = response.read(300).decode("utf-8", "replace")
            raise BrainError(f"The brain refused the request: {detail}")
        finished = False
        for line in response:
            if line.startswith(b"data: [DONE]"):
                finished = True
                break
            if line.startswith(b"data: "):
                event = json.loads(line[6:])
                if event.get("error"):
                    raise BrainError(f"The brain stopped: {event['error']}")
                for choice in event.get("choices") or []:
                    if text := choice.get("delta", {}).get("content"):
                        yield text
        job.check()
        if not finished:  # never pass off half a sentence as an answer
            raise BrainError("The brain stopped in the middle of its answer.")
    except (OSError, http.client.HTTPException) as error:
        job.check()  # a connection that Stop has cut is not a fault
        raise BrainError(f"Cannot reach the brain. Is Ollama running? ({error})") from None
    finally:
        job.sock = None
        connection.close()


NOT_AN_END = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|St|vs|approx|e\.g|i\.e|a\.m|p\.m)|(?:^|\s)[A-Z]|^\W*\d+)\.$")


def sentences(pieces):
    """Turn a stream of text pieces into whole sentences, each as soon as it is complete."""
    text = ""
    for piece in pieces:
        text += piece
        start = 0
        for end in re.finditer(r"[.!?…]+[\"'”’)\]]*(?=\s)|\n+", text):
            sentence = text[start:end.end()].strip()
            if sentence and not NOT_AN_END.search(sentence):
                yield sentence
                start = end.end()
        text = text[start:]
    if text.strip():
        yield text.strip()


def base_messages():
    """The start of the next conversation turn: fixed part first, then recent history."""
    messages = [{"role": "system", "content": system_prompt()}, *OPENING]
    for old_question, old_answer in history:
        messages += [{"role": "user", "content": old_question},
                     {"role": "assistant", "content": old_answer}]
    return messages


def prepare_brain(messages, turn, load=False):
    """Have the brain read everything the next question will start with, ahead of time.

    This model can only continue from exactly where it stopped, never rewind. The start
    ends with an answer, so it is left waiting right where the next question goes.
    """
    if not is_local():
        return
    started = time.perf_counter()
    try:
        if load:
            brain = BRAINS[current_brain]
            url = urllib.parse.urlsplit(brain["base_url"].replace("//localhost", "//127.0.0.1"))
            try:
                urllib.request.urlopen(urllib.request.Request(
                    f"{url.scheme}://{url.netloc}/api/generate",
                    json.dumps({"model": brain["model"], "keep_alive": KEEP_LOADED}).encode("utf-8"),
                    {"Content-Type": "application/json"}), timeout=MODEL_TIMEOUT).close()
            except OSError:
                pass  # not Ollama, or not running: the request below finds out which
        if turn == turns:  # a newer question reads all this by itself
            for _ in ask_brain(messages, 1, 0, Job()):
                pass
        if load:
            print(f"The brain is warm ({time.perf_counter() - started:.0f}s)", flush=True)
    except Exception as error:
        print(f"Could not warm the brain: {error}", flush=True)


def prepare_later(load=False):
    threading.Thread(target=prepare_brain, args=(base_messages(), turns, load), daemon=True).start()


# ---------------------------------------------------------------- retrieval

STOPWORDS = set("""
a about all also am an and any are as at be been but by can could did do does for from get
had has have he her him his how i if in into is it its me much my no not of on one or our per she
should so some tell than that the their them then there these they this those to up us was
we were what when where which who whom whose why will should must with would you your
""".split())
FOLLOW_UP = re.compile(
    r"\b(it|its|they|them|their|he|she|him|her|his|that|those|these|this|there)\b"
    r"|^\s*(and|what about|how about|why)\b", re.I)


def stem(word):
    """Crude on purpose: 'prices', 'pricing' and 'price' all become 'pric'."""
    # Speech recognition may write American spelling: 'harbor' must find 'harbour'.
    word = re.sub(r"(?<=[a-z]{3})our", "or", word)
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    for suffix in ("ing", "ed"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            word = word[:-len(suffix)]
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def keywords(text):
    return {stem(w) for w in re.findall(r"[^\W_]+", text.lower()) if w not in STOPWORDS}


class Notes:
    """The live search index: the notes behind graph-data.js, in the same order."""

    def __init__(self):
        self.lock = threading.RLock()
        self.mtime = None
        self.graph = {"nodes": [], "links": []}
        self.items = []

    def load(self):
        """Current notes; re-read only if build.py has rebuilt graph-data.js."""
        with self.lock:
            mtime = OUTPUT.stat().st_mtime_ns
            if mtime != self.mtime:
                self.graph = read_graph()
                self.items = [self._item(node) for node in self.graph["nodes"]]
                self.mtime = mtime
            return self.items

    def save(self, graph, items):
        """Write graph-data.js and switch the live index to match it."""
        with self.lock:
            write_graph(graph)
            self.graph, self.items = graph, items
            self.mtime = OUTPUT.stat().st_mtime_ns

    @staticmethod
    def _item(node):
        try:
            raw = read_note(ROOT / node["path"])
        except OSError:  # moved or deleted since the last build
            raw = node["excerpt"]
        text = plain_text(raw)
        return {"id": node["id"], "path": node["path"], "link": link_record(node["label"], raw), "label": node["label"], "text": text,
                "title_words": keywords(node["label"]), "words": keywords(text)}


def rank(notes, wanted):
    """Top (score, note) pairs by keyword overlap. Rare words count more, titles count most."""
    scored = []
    for note in notes:
        score = 0
        for word in wanted:
            hit = TITLE_WEIGHT * (word in note["title_words"]) + (word in note["words"])
            if hit:
                spread = sum(word in n["words"] or word in n["title_words"] for n in notes)
                score += hit * math.log(1 + len(notes) / spread)
        if score:
            scored.append((score, note))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    return scored[:TOP_NOTES]


def search(notes, wanted):
    return [note for _, note in rank(notes, wanted)]


def missing_words(question, notes):
    """Words of the question that appear in no note at all: a sign it is not covered."""
    known = set().union(*(n["words"] | n["title_words"] for n in notes))
    words = re.findall(r"[^\W_]+", question)
    return [w for w in words if keywords(w) - known]


SMALL_NUMBERS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
SMALL_NUMBERS.update({w: 10 * i for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)})
NUMBER_RUN = re.compile(r"\b(?:{0})(?:(?:[ -]|,? and |, )(?:{0}|hundred|thousand))*\b".format(
    "|".join(sorted(SMALL_NUMBERS, key=len, reverse=True))), re.I)


def digits(text):
    """'Six thousand eight hundred' -> '6,800', so numbers can be read and checked."""
    def convert(match):
        total = part = 0
        for word in re.findall(r"[a-z]+", match[0].lower()):
            if word == "thousand":
                total, part = total + part * 1000, 0
            elif word == "hundred":
                part *= 100
            elif word != "and":
                part += SMALL_NUMBERS[word]
        return f"{total + part:,}" if total + part >= 10 else match[0]
    text = NUMBER_RUN.sub(convert, text)
    return re.sub(r"([\d,]*\d) dollars\b", r"$\1", text)


def invented_numbers(answer, source):
    """Numbers in the answer that the brain was never shown."""
    def numbers(text):
        found = {n.replace(",", "") for n in re.findall(r"\d+(?:[.,:]\d+)*", text)}
        return found | {str(SMALL_NUMBERS[w]) for w in re.findall(r"[a-z]+", text.lower()) if w in SMALL_NUMBERS}
    answer = re.sub(r"\bone\b", "", answer, flags=re.I)  # usually a pronoun
    return numbers(answer) - numbers(source) - numbers(digits(source))


def passage(text, wanted, carried=frozenset(), limit=NOTE_CHARS):
    """The note's most relevant sentences, in order, within `limit` characters.

    Words carried over from the previous question count half.
    """
    if len(text) <= limit:
        return text
    parts = [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s]

    def relevance(index):
        words = keywords(parts[index])
        opening = 2 if index == 0 else 0  # the first sentence usually says what it is about
        return 2 * len(words & wanted) + len(words & carried) + opening

    chosen, used = [], 0
    for index in sorted(range(len(parts)), key=lambda i: (-relevance(i), i)):
        if used + len(parts[index]) + 1 <= limit:
            chosen.append(index)
            used += len(parts[index]) + 1
    return " ".join(parts[i] for i in sorted(chosen)) or text[:limit]


# ---------------------------------------------------------------- chat

# Small talk and opinions: answered without notes, so they never move the camera.
SMALL_TALK = re.compile(r"""
    ^\W*(hello|hi|hey|good\ (morning|afternoon|evening|night|day)|thanks?|thank\ you|cheers
        |bye|goodbye|well\ done|sorry)(\ (there|jarvis|sir|again|very\ much|so\ much))*\W*$
  | \bhow\ are\ you\b | \bwho\ are\ you\b | \bwhat\ are\ you\b | \bare\ you\ (a|an|real|human|alive|happy|sure\ you)\b
  | \b(which|what)\ (ai\ |language\ |underlying\ |current\ )?(model|brain)\b
  | \byour\ (name|opinion|view|thoughts?|favou?rite|job|model|brain|day|running\ costs?)\b
  | \b(do|does|would|did)\ you\ cost\b | \bcosts?\ (me\ )?to\ run\ you\b
  | \b(do|would|don't)\ you\ (ever\ |really\ |actually\ )?(like|love|hate|enjoy|prefer|think|believe|feel|mind|dream|rather|agree)\b
  | \bwhat\ (do|would)\ you\ (think|make|say)\b | \btell\ me\ (a\ joke|something\ funny|about\ yourself)\b
  | \bwhat\ (day|date|year)\ is\ it\b | \btoday's\ date\b
  | \b(better|worse)\ than\b | \b(over|under)rated\b
""", re.I | re.X)

MODEL_WORDS = re.compile(r"\b(which|what|your) (ai |language |underlying |current )?(model|brain)\b", re.I)
DATE_WORDS = re.compile(r"\b(today|tomorrow|yesterday|date|what day|year|month|week)\b", re.I)

# Requests to do something. Nothing here can act yet, and a small model will happily
# claim it did, so the code answers these itself with NO_RECEIPT. When an action is
# really added, run it here and pass its "RECEIPT: ..." to the brain.
POLITE = r"(please|can you|could you|will you|would you)( please)?\s+"
ACTION = re.compile(rf"""
    ^\W*((hey\ )?jarvis\W+)?(?P<polite>{POLITE})?(
      remember\ (to|this|my|me)\b
      | (send|delete|remove|remind|add|create|buy|cancel|pay|update)\ \w
      | (e-?mail|text|phone|call)\ (?!open|newsletter|list|address|subscriber|number|out|rate)\w
      | (book|order|schedule|post|print|save|write|change|move|set|turn|start|open|close|play)
        \ ((up|on|off)\ )?(the|an?|my|our|it|them|me|us|some|more|another|something|this|that|to|\d+)\b
    )""".replace(POLITE, POLITE.replace(" ", r"\ ")), re.I | re.X)


def classify(question):
    """Decide what a question is before anything is looked up, said or moved."""
    action = ACTION.search(question)
    if action and (action["polite"] or not question.rstrip().endswith("?")):
        return "ACTION"
    return "CHAT" if SMALL_TALK.search(question) else "NOTES"


REMEMBER = re.compile(r"^\W*(?:(?:hey )?jarvis\W+)?(?:please )?remember that\b[\s,:;.-]*", re.I)

# Asked only when the notes have no answer. Anything about the business, its people or
# private details stays "not covered": when in doubt it is private, never a guess.
PRIVATE = re.compile(
    r"\b(we|we're|us|our|ours|my|mine)\b|\b(did|have|am|was|do) i\b(?! (boil|cook|make|get|say|spell|convert))"
    r"|\bi (have|had|am|was|said|did)\b"
    r"|\b(phone|mobile|account|card|pin) numbers?\b|\b(passwords?|birthdays?|salar(y|ies)|home address)\b", re.I)
BUSINESS = re.compile(
    r"\b(landlord|landlady|suppliers?|customers?|clients?|staff|employees?|colleagues?|boss|owner|manager"
    r"|accountant|rota|payroll|wages?|invoices?|contracts?|rent|lease|insurance|profits?|revenue|turnover"
    r"|wholesale|subscribers?|stall|till|van|shop|roastery|business|company|loan|budget|developer)\b", re.I)
EXPLAIN = re.compile(r"^\W*(what (is|are) (an? )?\w+\W*$|what is an? |explain |define |what does .+ mean|how do(es)? (?!the ).+ work)", re.I)
PUBLIC_NAMES = set("""january february march april may june july august september october november
december monday tuesday wednesday thursday friday saturday sunday christmas easter brazil brazilian
ethiopia ethiopian instagram""".split())

LIVE = re.compile(r"\b(weather|forecast|news|headlines|stock market|share price|exchange rate|traffic|temperature (outside|today))\b", re.I)
# These could also be about the notes, so they only count when the notes do not know the subject.
MAYBE_LIVE = re.compile(
    r"\b(opening (hours|times)|what time (does|do|is|are) .*(open|close)|open (now|today|tonight)|prices?"
    r"|how much (is|are) (an?|the)|how much (does|do) .*cost|latest|right now|tonight|who won|score"
    r"|current (price|president|prime minister|champion|time))\b", re.I)


def own_names(notes):
    """Names from the notes (people, firms), lowercased: always capital, never a title word."""
    text = "\n".join(n["text"] for n in notes)
    titles = set().union(*(n["link"]["title"].split() for n in notes)) if notes else set()
    capital = {w.lower() for w in re.findall(r"(?<=[a-z,] )[A-Z][a-z]+", text)}
    return capital - set(re.findall(r"\b[a-z]+\b", text)) - titles - PUBLIC_NAMES - {n + "s" for n in PUBLIC_NAMES}


def is_private(question, notes):
    words = set(re.findall(r"[a-z]+", question.lower()))
    return bool(PRIVATE.search(question) or words & own_names(notes)
                or BUSINESS.search(question) and not EXPLAIN.search(question))


def names_a_note(wanted, found):
    """True when the question uses at least two words of a matching note's title."""
    return any(len(note["title_words"] & wanted) >= 2 for note in found)


# How an answer admits that the notes were no help.
NOT_COVERED = re.compile(
    r"\bnotes?\b[^.;]{0,30}\b(not|n't|no|silent|nothing|lack)\b|\bno (mention|record|information)\b|\bnot (covered|mentioned|recorded)\b",
    re.I)

NOTES = Notes()
BUTLER = Butler()
turns = 0                      # questions put to the brain so far
last_topic = set()             # keywords of the last question that was not small talk
last_private = False           # whether that question was about the business
history = deque(maxlen=2)      # (question, answer) pairs
chat_lock = threading.Lock()   # one question at a time: the CPU can only run one


def reply(answer, nodes=()):
    return {"answer": answer, "nodes": list(nodes), "brain": current_brain,
            "model": BRAINS[current_brain]["model"]}


def think(messages, temperature, job):
    """Yield the brain's answer sentence by sentence."""
    for budget in TOKEN_BUDGETS:
        empty = True
        for sentence in sentences(ask_brain(messages, budget, temperature, job)):
            empty = False
            yield sentence
        if not empty:
            return
    raise BrainError("The brain returned an empty answer twice.")


def unquoted(sentence):
    """Without the quotation marks a small model likes to put around its whole answer."""
    if sentence.count('"') % 2 or sentence[0] == sentence[-1] == '"' and sentence.count('"') == 2:
        return sentence.strip('"').strip()
    return sentence


def supporting_sentence(note, text):
    """The sentence of a note that an answer most likely came from."""
    words = keywords(text)
    return max(re.split(r"(?<=[.!?])\s+|\n+", note["text"]), key=lambda s: len(keywords(s) & words))


def chat(question, job=None):
    """Answer one question. Each sentence goes to job.emit the moment it is safe to say."""
    global last_topic, last_private, turns
    job = job or Job()
    said = []

    def say(sentence):
        job.check()
        said.append(sentence)
        job.emit(sentence)

    def scripted(line, *extra):
        say(line)
        return reply(line, *extra)

    if REMEMBER.match(question):  # a real action, so it comes before the refusals
        added = remember(question)
        return {**scripted(added["answer"], [added["node"]["id"]]), "added": added}
    # Not kept in the history, so the brain stays parked and ready for a real question.
    if line := BUTLER.small_talk(question):
        return scripted(line)
    with chat_lock:
        job.check()  # it may have been called off while waiting its turn
        kind = classify(question)
        if kind == "ACTION":
            return scripted(NO_RECEIPT)

        notes = NOTES.load()
        wanted = keywords(question)
        carried, found, missing = set(), [], []
        if kind == "NOTES":
            follow_up = FOLLOW_UP.search(question)
            if follow_up:
                carried = last_topic - wanted  # "how much is it?" needs the old topic
            scored = rank(notes, wanted | carried)
            found = [note for _, note in scored]
            missing = missing_words(question, notes)

            # Notes first. Only a question they cannot know goes any further.
            private = is_private(question, notes) or bool(follow_up and last_private)
            unknown = missing or not found or any(
                not any(w in n["words"] or w in n["title_words"] for n in notes) for w in carried)
            covered = names_a_note(wanted | carried, found)
            if not covered and (LIVE.search(question)
                                or unknown and not private and MAYBE_LIVE.search(question)):
                return scripted(NO_INTERNET)
            if unknown and not covered and not private:
                kind, found = "GENERAL", []
            last_topic, last_private = wanted | carried, private or covered or not unknown
            if kind == "NOTES" and not found:
                return scripted(NOTHING_FOUND)

        # Everything that changes per turn goes last, after the part the brain already knows.
        turn = ""
        if DATE_WORDS.search(question):  # otherwise it is read for nothing, or chatted about
            today = date.today()
            turn = f"Today is {today:%A} {today.day} {today:%B %Y}.\n"
        reminder = REMINDER[kind]
        if kind == "NOTES":
            limit = lambda score: NOTE_CHARS if score >= CLOSE_MATCH * scored[0][0] else WEAK_CHARS
            context = "\n\n".join(
                f"[{n['label']}]\n{passage(n['text'], wanted, carried, limit(score))}"
                for score, n in scored)
            turn += f"NOTES:\n{context}\n\nQUESTION: {question}"
            if missing:
                turn += f"\n{UNKNOWN.format(', '.join(missing))}"
        else:
            turn += f"{kind}: {question}"
        about_model = kind == "CHAT" and MODEL_WORDS.search(question)
        if about_model:
            reminder = ABOUT_MODEL
        elif kind == "CHAT" and is_local() and re.search(r"\bcosts?\b", question, re.I):
            reminder = ABOUT_COST
        turn += f"\n{reminder}"

        def deliver(messages, temperature, source):
            """Say each sentence once it has passed. False: one had a number not in the notes."""
            with closing(think(messages, temperature, job)) as answer:
                for sentence in answer:
                    sentence = unquoted(sentence)
                    if kind == "NOTES":
                        sentence = digits(sentence)
                        if sentence[-1].isalnum():
                            sentence += "."  # a remark may follow
                        if invented_numbers(sentence, source):
                            return False
                    elif kind == "GENERAL" and not said:
                        sentence = re.sub(r"^\W*(this is )?not from your notes[\s,]*(sir)?\W*", "", sentence, flags=re.I)
                        sentence = sentence and GENERAL_PREFIX + sentence
                    words = keywords(sentence)
                    repeated = said and len(words - keywords(" ".join(said))) <= len(words) * 0.4
                    if not sentence or repeated:
                        continue
                    say(sentence)
                    if len(said) >= MAX_SENTENCES[kind]:
                        break  # closing the connection stops the brain too
            return True

        turns += 1
        try:
            messages = base_messages() + [{"role": "user", "content": turn}]
            if about_model:  # checked as a whole before he says a word of it
                answer = " ".join(think(messages, 0.6, job))
                say(answer if BRAINS[current_brain]["model"].lower() in answer.lower() else f"I am {which_brain()}, sir.")
            elif not deliver(messages, TEMPERATURE[kind], turn):
                # One steadier attempt: the best note alone, no history to copy from.
                turn = (f"NOTES:\n{passage(found[0]['text'], wanted, carried)}\n\n"
                        f"QUESTION: {question}\n{COPY_NUMBER}")
                if not deliver([*messages[:1 + len(OPENING)], {"role": "user", "content": turn}], 0, turn):
                    say(REST_IN_NOTE if said else BAD_NUMBER)

            answer = " ".join(said)
            history.append((question, answer.removeprefix(GENERAL_PREFIX)))  # facts only, no remark
            if kind == "NOTES":
                if NOT_COVERED.search(answer):
                    found = []  # the answer came from no note, so point at none
                elif said[-1] not in (BAD_NUMBER, REST_IN_NOTE):
                    remark = BUTLER.remark(question, answer, supporting_sentence(found[0], f"{question} {answer}"))
                    if remark:
                        say(remark)
            return reply(" ".join(said), [n["id"] for n in found])
        finally:
            prepare_later()  # while he speaks, read ahead for the next question


# ---------------------------------------------------------------- new notes

CAPTURES = NOTES_DIR / "captures"
TEST_TITLE = "Preflight test"  # the only notes the server will ever delete
WEAK_ENDINGS = set("a an the of to and or is are be in on at for with by from that should".split())


def title_from(text):
    """A readable, Windows-safe file name from the first few words."""
    words = re.sub(r'[<>:"/\\|?*\[\]#^\x00-\x1f]', " ", text).split()
    title = words[:8]
    while len(words) > len(title) > 2 and title[-1].lower() in WEAK_ENDINGS:
        title.pop()
    title = " ".join(title)[:60].strip(" .,;:!-'") or "Note"
    if re.fullmatch(r"con|prn|aux|nul|com\d|lpt\d", title, re.I):
        title += " note"
    return title[0].upper() + title[1:]


def add_note(text, title=None, folder=CAPTURES):
    """THE way a note is created: file, graph-data.js, live index. Returns its index.

    All or nothing: if any step fails the file is removed again and the error raised,
    so nobody is ever told a note exists when it cannot be found.
    """
    text = text.strip()
    if not text:
        raise ValueError("There was nothing to write down.")
    title = title or title_from(text)
    with NOTES.lock:
        items = NOTES.load()
        words = keywords(f"{title} {text}")
        related = search(items, words)
        body = text[0].upper() + text[1:] + ("" if text[-1] in ".!?" else ".")
        today = date.today()
        content = f"# {title}\n\n{body}\n\nCaptured on {today.day} {today:%B %Y}.\n"
        # A real wikilink, so build.py finds the same link later. Only for a real relation.
        if related and len(words & (related[0]["words"] | related[0]["title_words"])) >= 2 \
                and f" {normalise(related[0]['label'])} " not in f" {normalise(content)} ":
            content += f"\nRelated: [[{related[0]['label']}]]\n"

        folder.mkdir(parents=True, exist_ok=True)
        number = 1
        while True:
            path = folder / (f"{title}.md" if number == 1 else f"{title} {number}.md")
            try:
                file = open(path, "x", encoding="utf-8", newline="\n")  # never overwrites
                break
            except FileExistsError:
                number += 1
        try:
            with file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            index = len(items)
            node = make_node(index, path, read_note(path))
            item = Notes._item(node)
            known = {i["link"]["title"] for i in items} | {item["link"]["title"]}
            links = [{"source": i["id"], "target": index} for i in items
                     if are_linked(i["link"], item["link"], known)]
            NOTES.save({"nodes": NOTES.graph["nodes"] + [node], "links": NOTES.graph["links"] + links},
                       items + [item])
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return index


def remember(text):
    """File a dictated thought and describe it for the viewer's addNote()."""
    text = REMEMBER.sub("", text).strip()
    with NOTES.lock:
        index = add_note(text)
        node = NOTES.graph["nodes"][index]
        nearest = search(NOTES.items[:index], NOTES.items[index]["words"])
        return {"node": node, "parent": nearest[0]["id"] if nearest else None,
                "links": [link for link in NOTES.graph["links"] if link["target"] == index],
                "answer": REMEMBERED.format(node["label"])}


def remove_test_note(path):
    """Undo a preflight capture everywhere. Refuses anything that is not one."""
    global last_topic, last_private
    with chat_lock, NOTES.lock:
        items = NOTES.load()
        item = next((i for i in items if i["path"] == path), None)
        if not item or not item["label"].startswith(TEST_TITLE) or (ROOT / path).resolve().parent != CAPTURES.resolve():
            return None
        gone = item["id"]
        (ROOT / path).unlink(missing_ok=True)
        new_id = lambda i: i - (i > gone)
        nodes = [{**n, "id": new_id(n["id"])} for n in NOTES.graph["nodes"] if n["id"] != gone]
        links = [{"source": new_id(k["source"]), "target": new_id(k["target"])}
                 for k in NOTES.graph["links"] if gone not in (k["source"], k["target"])]
        NOTES.save({"nodes": nodes, "links": links},
                   [{**i, "id": new_id(i["id"])} for i in items if i["id"] != gone])
        try:
            CAPTURES.rmdir()  # only succeeds when empty
        except OSError:
            pass
        history.clear()  # the test must not linger in the conversation either
        last_topic, last_private = set(), False
        prepare_later()
        return {"notes": len(NOTES.items)}


# ---------------------------------------------------------------- http

class Handler(SimpleHTTPRequestHandler):
    # Explicit, because Windows can map .js to text/plain in the registry.
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".html": "text/html; charset=utf-8",
                      ".js": "text/javascript; charset=utf-8"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(VIEWER), **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_body(self, field):
        """The named text field of a JSON request, or None after sending an error."""
        # Other websites open in the browser must not be able to use this server.
        if (self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
                or self.headers.get_content_type() != "application/json"):
            self.send_json(403, {"error": f"Send JSON to http://127.0.0.1:{PORT}"})
            return None
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_BODY:
                self.close_connection = True
                self.send_json(413, {"error": NOT_REMEMBERED.format("It is too long for one note.")
                                     if self.path == "/remember" else "That is too long."})
                return None
            value = json.loads(self.rfile.read(length))[field].strip()
            if value:
                return value
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        self.send_json(400, {"error": f'Expected {{"{field}": "..."}}'})
        return None

    def do_POST(self):
        if self.path == "/chat":
            question = self.read_body("question")
            if question:
                self.answer_chat(question)
        elif self.path == "/remember":
            text = self.read_body("text")
            if text:
                self.answer_remember(text)
        else:
            self.send_json(404, {"error": "Not found"})

    def do_DELETE(self):
        if self.path != "/remember":
            return self.send_json(404, {"error": "Not found"})
        path = self.read_body("path")
        if path:
            result = remove_test_note(path)
            self.send_json(200 if result else 404, result or {"error": "Not a preflight test note"})

    def answer_remember(self, text):
        try:
            result = remember(text)
        except Exception as error:  # whatever went wrong, the user must hear about it
            print(f"/remember FAILED: {error!r}", flush=True)
            reason = getattr(error, "strerror", None) or str(error) or type(error).__name__
            return self.send_json(500, {"error": NOT_REMEMBERED.format(f"The reason: {reason.rstrip('.')}.")})
        print(f"/remember {result['node']['path']}", flush=True)
        self.send_json(200, result)

    def answer_chat(self, question):
        """Reply as lines of JSON: {"sentence"} for each sentence, then {"answer", "nodes", ...}.

        A failure before the first sentence is a plain error status; after it, an {"error"} line.
        """
        started = time.perf_counter()
        first = None

        def send(event):
            nonlocal first
            try:
                if first is None:
                    first = time.perf_counter() - started
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                    self.end_headers()
                self.wfile.write(json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n")
            except OSError:
                job.cancelled = True
                raise Cancelled from None

        job = Job(lambda sentence: send({"sentence": sentence}))
        finished = threading.Event()
        threading.Thread(target=self.watch_for_stop, args=(job, finished), daemon=True).start()
        try:
            result = chat(question if REMEMBER.match(question) else question[:MAX_QUESTION_CHARS], job)
            send(result)
            print(f"/chat first {first:.1f}s, all {time.perf_counter() - started:.1f}s nodes={result['nodes']}", flush=True)
        except Cancelled:
            print(f"/chat stopped after {time.perf_counter() - started:.1f}s", flush=True)
        except Exception as error:
            print(f"/chat FAILED: {error!r}", flush=True)
            line = (NOT_REMEMBERED.format(f"The reason: {error}.") if REMEMBER.match(question)
                    else str(error) if isinstance(error, BrainError) else f"Something went wrong: {error}")
            try:
                if first is None:
                    self.send_json(502, {"error": line})
                else:
                    send({"error": line})
            except (Cancelled, OSError):
                pass
        finally:
            finished.set()

    def watch_for_stop(self, job, finished):
        """Stop and Escape drop the connection. Notice at once, even while the brain is reading."""
        while not finished.wait(0.2):
            try:
                gone = select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK)
            except (OSError, ValueError):
                gone = True
            if gone:
                return job.cancel()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two copies share the port silently.
    allow_reuse_address = sys.platform != "win32"


def main():
    if not (VIEWER / "graph-data.js").exists():
        sys.exit("viewer/graph-data.js is missing. Run: python build.py")
    try:
        server = Server((HOST, PORT), Handler)
    except OSError as error:
        sys.exit(f"Cannot use port {PORT}; is Jarvis already running? ({error})")
    print(f"Jarvis: http://{HOST}:{PORT}  brain: {current_brain} "
          f"({BRAINS[current_brain]['model']})  Ctrl+C to stop", flush=True)
    BUTLER.load()
    NOTES.load()
    prepare_later(load=True)  # in the background: the page is served straight away
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
