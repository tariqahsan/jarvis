const FINISH_MS = 900;             // silence after a phrase that ends the whole sentence
const ALLOW_ONLINE_VOICE = false;  // true also permits Google's voices, which send answers to Google
const GREETING = "Hello, sir.";

// ---- voice routes: checked, in order, before any sentence goes to the brain.
// To add one: VOICE_ROUTES.push({ pattern: /^go home$/i, handler: match => closeNode() });
// Patterns see the sentence without the wake word or closing punctuation.
// "instant" routes also fire on a single phrase, without waiting for FINISH_MS.
const VOICE_ROUTES = [
  { pattern: /^stop(?:[ ,.!]+stop)*$/i, instant: true, handler: () => stopEverything() },
  { pattern: /^(?:please )?remember that\b[\s,:;.-]*([^]*)$/i, handler: match => remember(match[1].trim()) },
  { pattern: /^wait(?:[ ,.!]+wait)*$/i, instant: true, handler: () => { stopSpeaking(); clearBuffer(); } },
];

function runRoute(sentence, instantOnly = false) {
  const text = withoutName(sentence).trim().replace(/[\s.,!?]+$/, "");
  for (const route of VOICE_ROUTES) {
    if (instantOnly && !route.instant) continue;
    const match = text.match(route.pattern);
    if (match) {
      route.handler(match, text);
      return true;
    }
  }
  return false;
}

// The one way in for typed and spoken sentences.
function submitSentence(sentence) {
  if (!runRoute(sentence) && !thinking) ask(sentence);
}

// ---- speaking
let speaking = false;
let heldLine = "";         // a line that arrived before the first click
let clicked = false;
let speechTurn = 0;        // makes callbacks from a cancelled line harmless
let watchdog = 0;
let utterances = [];       // those still to be said. Chrome can drop onend if an utterance is garbage collected

function pickVoice() {
  const voices = speechSynthesis.getVoices().filter(v => v.localService || ALLOW_ONLINE_VOICE);
  const british = v => /^en[-_]GB/i.test(v.lang);
  return voices.find(v => british(v) && v.localService) || voices.find(british)
    || voices.find(v => /^en/i.test(v.lang)) || null;
}

// The ONLY function that makes sound. With queue = true the text is said after
// whatever is already being spoken, otherwise it replaces it.
async function speak(text, queue = false) {
  if (new URLSearchParams(location.search).get("mute") === "1") return;
  if (!("speechSynthesis" in window)) return;
  if (!clicked) { heldLine = queue ? `${heldLine} ${text}`.trim() : text; return; }

  if (!queue) stopSpeaking();
  const turn = speechTurn;
  speaking = true;
  syncListening();
  if (!speechSynthesis.getVoices().length) {  // the list loads late on a fresh page
    await new Promise(done => {
      speechSynthesis.addEventListener("voiceschanged", done, { once: true });
      setTimeout(done, 1500);
    });
    if (turn !== speechTurn) return;
  }

  const voice = pickVoice();
  if (!voice) return finishSpeaking(turn);  // never fall through to an online default
  // One utterance per sentence, because Chrome can cut off long ones.
  const parts = text.replace(/[*_#`]/g, "").split(/(?<=[.!?])\s+|\n+/).filter(part => part.trim());
  if (!parts.length && !utterances.length) return finishSpeaking(turn);
  for (const part of parts) {
    const line = new SpeechSynthesisUtterance(part);
    line.voice = voice;
    line.lang = voice.lang;
    line.onend = line.onerror = () => {
      if (turn !== speechTurn) return;
      utterances = utterances.filter(other => other !== line);
      if (!utterances.length) finishSpeaking(turn);
    };
    utterances.push(line);
    speechSynthesis.speak(line);
  }

  // If the engine dies without telling us, don't stay deaf forever.
  clearInterval(watchdog);
  let quiet = 0;
  watchdog = setInterval(() => {
    if (turn !== speechTurn) return clearInterval(watchdog);
    quiet = speechSynthesis.speaking || speechSynthesis.pending ? 0 : quiet + 1;
    if (quiet >= 3) finishSpeaking(turn);
  }, 1000);
}

function finishSpeaking(turn) {
  if (turn !== speechTurn) return;
  speechTurn++;
  speaking = false;
  utterances = [];
  syncListening();
}

function stopSpeaking() {
  heldLine = "";
  if (!speaking) return;
  speechSynthesis.cancel();
  finishSpeaking(speechTurn);
}

function stopEverything() {
  answering?.abort();  // the server notices and stops the brain as well
  micOn = false;
  clearBuffer();
  stopSpeaking();
  syncListening();
}

addEventListener("click", () => {
  if (clicked) return;
  clicked = true;
  speak(heldLine || GREETING);
}, true);
addEventListener("pagehide", () => window.speechSynthesis?.cancel());

// ---- the finish window
let buffer = "";
let interim = "";
let finishTimer = 0;

function clearBuffer() {
  clearTimeout(finishTimer);
  buffer = interim = "";
}

const WAKE_WORD = /^\s*(?:hey[\s,]+)?jarvis\b[\s,.!?:;-]*/i;
const isForMe = text => !handsFree || WAKE_WORD.test(text);
const withoutName = text => text.replace(WAKE_WORD, "");

function restartFinishTimer() {
  clearTimeout(finishTimer);
  if (buffer) finishTimer = setTimeout(finishSentence, FINISH_MS);
}

function hearPartial(text) {
  const withdrawn = interim.trim() && !text.trim();  // Chrome sometimes takes a guess back
  interim = text;
  if (text.trim()) clearTimeout(finishTimer);  // still talking: the next final restarts it
  else if (withdrawn) restartFinishTimer();
}

function hearFinal(text) {
  interim = "";
  if (runRoute(withoutName(text), true)) return clearBuffer();
  buffer = `${buffer} ${text}`.replace(/\s+/g, " ").trim();
  restartFinishTimer();
}

function finishSentence() {
  const sentence = buffer;
  clearBuffer();
  if (!isForMe(sentence)) return flash("ignored, no \"Jarvis\"");  // the words are gone here
  const request = withoutName(sentence).trim();
  micOn = false;
  if (request) submitSentence(request);
  syncListening();
}

// ---- listening
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
const SPEECH_LANG = /^en-/i.test(navigator.language) ? navigator.language : "en-US";
let micOn = false;         // the microphone button: one sentence, then off
let handsFree = false;     // the toggle: keeps listening for the wake word
let recognizer = null;
let restartTimer = 0;
let failures = 0;
let onDevice = false;
let preparing = false;

const mayListen = () => (micOn || handsFree) && !preparing && !thinking && !speaking;

// Call after any state change; starts or stops the microphone to match.
function syncListening() {
  if (!mayListen()) {
    clearTimeout(restartTimer);
    restartTimer = 0;
    if (recognizer) {
      const old = recognizer;
      recognizer = null;  // its late results are ignored
      old.abort();
      clearBuffer();
    }
  } else if (!recognizer && !restartTimer) {
    // The short delay lets the last echo of the spoken answer die away.
    restartTimer = setTimeout(() => { restartTimer = 0; startListening(); }, 300);
  }
  showStatus();
}

function startListening() {
  if (!mayListen() || recognizer) return;
  const session = recognizer = new Recognition();
  session.lang = SPEECH_LANG;
  session.continuous = true;
  session.interimResults = true;
  if (onDevice) session.processLocally = true;
  let problem = "";

  session.onresult = event => {
    if (session !== recognizer) return;
    failures = 0;
    let partial = "";
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const text = event.results[i][0].transcript;
      if (!event.results[i].isFinal) partial += text;
      else {
        hearFinal(text);
        if (session !== recognizer) return;  // that phrase ended the session
      }
    }
    hearPartial(partial);
    showStatus();
  };
  session.onerror = event => { problem = event.error; };
  session.onend = () => {
    if (session !== recognizer) return;
    recognizer = null;
    if (interim.trim()) hearFinal(interim);  // Chrome closed mid-phrase: keep the words
    if (problem && problem !== "no-speech") failures++;
    if (["not-allowed", "service-not-allowed", "audio-capture", "language-not-supported"].includes(problem) || failures > 4) {
      micOn = handsFree = false;
      clearBuffer();
      flash(problem === "not-allowed" ? "microphone blocked: allow it in the address bar"
        : problem === "audio-capture" ? "no microphone found" : `speech recognition failed (${problem})`, 8000);
    } else if (micOn && !handsFree && !buffer && problem === "no-speech") {
      micOn = false;
      flash("didn't hear anything");
    }
    syncListening();  // Chrome ends sessions by itself; carry on if still wanted
  };
  try { session.start(); } catch (error) { problem = error.name; session.onend(); }
  showStatus();
}

// Installs Chrome's free on-device speech pack once, so audio stays on this PC.
async function prepareOnDevice() {
  if (onDevice || !Recognition.available) return;
  const options = { langs: [SPEECH_LANG], processLocally: true };
  preparing = true;
  syncListening();
  try {
    onDevice = await Recognition.available(options) === "available" || await Recognition.install(options);
  } catch { /* stays false */ }
  preparing = false;
}

async function toggleMic() {
  if (preparing) return;
  if (micOn) { micOn = false; clearBuffer(); return syncListening(); }
  stopSpeaking();
  micOn = true;
  await prepareOnDevice();
  syncListening();
}

async function toggleHandsFree() {
  if (preparing) return;
  handsFree = !handsFree;
  micOn = false;
  clearBuffer();
  if (handsFree) {
    await prepareOnDevice();
    if (!onDevice) {
      // Without the pack Chrome would stream everything said in the room to Google.
      handsFree = false;
      flash("hands-free needs Chrome's offline speech pack, which did not install", 8000);
    }
  }
  syncListening();
}

// ---- status line
let notice = "";
let noticeTimer = 0;
let thinkingSince = 0;

function flash(text, ms = 2500) {
  notice = text;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { notice = ""; showStatus(); }, ms);
  showStatus();
}

function showStatus() {
  const heard = `${buffer} ${interim}`.trim();
  let state = "ready", text = "ready";
  if (speaking) state = text = "speaking";
  else if (thinking) {
    state = "thinking";
    text = `thinking ${Math.round((performance.now() - thinkingSince) / 1000)} s`;
  } else if (preparing) [state, text] = ["thinking", "getting the offline speech pack, one time only"];
  // Speech without the wake word is never shown, only that something was ignored.
  else if (heard && isForMe(heard)) [state, text] = ["heard", `heard: ${heard}`];
  else if (notice) text = notice;
  else if (mayListen()) {
    state = "listening";
    text = recognizer ? "listening" : "listening in a moment";
    if (recognizer && handsFree && !micOn) text += " for \"Jarvis\"";
    if (!onDevice) text += " (Chrome sends this audio to Google)";
  }
  $("status").dataset.state = state;
  $("status-text").textContent = text;
  $("mic").setAttribute("aria-pressed", micOn);
  $("mic").disabled = thinking || preparing;
  $("hands-free").setAttribute("aria-pressed", handsFree);
  $("stop").hidden = !speaking && !thinking;
}

if (Recognition) {
  $("mic").onclick = toggleMic;
  $("hands-free").onclick = toggleHandsFree;
} else {
  $("mic").hidden = $("hands-free").hidden = true;
}
$("stop").onclick = stopEverything;
addEventListener("keydown", event => {
  if (event.key !== "Escape") return;
  if (speaking || thinking || micOn) stopEverything();
  else closeNode();
});
showStatus();
