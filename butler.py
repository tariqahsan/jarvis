"""Jarvis's scripted wit: reads remarks.txt and never repeats a line too soon."""
import random
import re
from collections import Counter
from pathlib import Path

REMARKS = Path(__file__).resolve().parent / "remarks.txt"
LITTLE_WORDS = set("jarvis sir please today really just so very well oh then now again hey ok okay".split())
CONTRACTIONS = {"'m": " am", "'re": " are", "'s": " is", "don't": "do not", "n't": " not"}


def plain(text):
    """Lowercase words only, with contractions spelled out. Keeps the $ sign as a word."""
    text = text.lower().replace("’", "'")
    for short, full in CONTRACTIONS.items():
        text = text.replace(short, full)
    return " ".join(re.findall(r"\w+|\$", text))


def trimmed(text):
    words = plain(text).split()
    return " ".join(w for w in words if w not in LITTLE_WORDS) or " ".join(words)


class Butler:
    def __init__(self, path=REMARKS):
        self.path = path
        self.mtime = None
        self.groups = {}     # topic -> remarks
        self.words = {}      # topic -> the words that choose it
        self.bad_news = []
        self.replies = {}    # phrase -> (name of its set, lines)
        self.used = {}       # set of lines -> those already said this time round
        self.turns = []      # a shuffled bag: two answers in three get a remark

    def load(self):
        """Re-read the file if it was edited. Without a readable file he is merely serious."""
        try:
            mtime = self.path.stat().st_mtime_ns
            if mtime == self.mtime:
                return
            text = self.path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            if self.mtime is None:
                print(f"remarks.txt was not read, so no wit today: {error}", flush=True)
                self.mtime = 0
            return
        self.mtime = mtime
        groups, words, bad_news, replies, lines = {}, {}, [], {}, []
        for number, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            heading = re.fullmatch(r"\[(remarks|reply|no remarks)\s*:?\s*(.*)\]", line, re.I)
            if not line or line.startswith("#"):
                continue
            if heading:
                kind, name = heading[1].lower(), heading[2].strip()
                lines = []
                if kind == "remarks":
                    groups[name.lower()] = lines
                elif kind == "reply":
                    replies.update({trimmed(phrase): (name, lines) for phrase in name.split("|") if phrase.strip()})
            elif line.lower().startswith("words:") and kind != "reply":
                found = [plain(w) for w in line[6:].split(",") if w.strip()]
                if kind == "remarks":
                    words[name.lower()] = found
                else:
                    bad_news = found
            elif kind == "remarks" and re.search(r"\d", line):
                print(f"remarks.txt line {number} skipped, a remark must not contain numbers: {line}", flush=True)
            else:
                lines.append(line)
        self.groups, self.words, self.bad_news, self.replies = groups, words, bad_news, replies

    def pick(self, name, lines):
        """A random line not said since this set was last used up."""
        used = self.used.setdefault(name, [])
        fresh = [line for line in lines if line not in used]
        if not fresh:
            # Start again, but never with the line that has only just been said.
            del used[:-1]
            fresh = [line for line in lines if line not in used] or lines
        choice = random.choice(fresh)
        used.append(choice)
        return choice

    def small_talk(self, sentence):
        """The scripted reply when the whole sentence is a known phrase, else None."""
        self.load()
        name, lines = self.replies.get(trimmed(sentence), (None, []))
        return self.pick(name, lines) if lines else None

    def remark(self, question, answer, source=""):
        """One remark for an answer from the notes, or None: sometimes, and always for bad news."""
        self.load()
        said = f" {plain(question)} {plain(answer)} "
        if any(f" {word} " in f"{said}{plain(source)} " for word in self.bad_news):
            return None
        if not self.turns:
            self.turns = random.sample([True, True, False], 3)
        if not self.turns.pop():
            return None
        asked = f" {plain(question)} "
        score = Counter({topic: sum((f" {w} " in said) + (f" {w} " in asked) for w in words)
                         for topic, words in self.words.items() if self.groups.get(topic)})
        topic = max(score, key=score.get) if any(score.values()) else "general"
        lines = self.groups.get(topic)
        return self.pick(topic, lines) if lines else None
