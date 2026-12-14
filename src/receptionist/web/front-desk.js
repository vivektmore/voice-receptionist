// The front desk page: takes the calls the receptionist hands over. It signs in to Azure
// Communication Services as the front desk's identity and waits for the agent to ring it in,
// shows each handoff's summary card as it arrives, and keeps the list of missed handoffs.
// Every value from a card is set as text, never as markup.
import { CallClient } from "https://cdn.jsdelivr.net/npm/@azure/communication-calling@1.46.1/+esm";
import { AzureCommunicationTokenCredential } from "https://cdn.jsdelivr.net/npm/@azure/communication-common@2.5.0/+esm";

const answerButton = document.getElementById("answer");
const hangUpButton = document.getElementById("hang-up");
const statusText = document.getElementById("status");
const incomingList = document.getElementById("incoming");
const incomingHeading = document.getElementById("incoming-heading");
const missedList = document.getElementById("missed");

const REASONS = {
  emergency: "Emergency",
  asked_for_person: "Asked for a person",
  cannot_help: "The agent could not help",
  repeated_failure: "A tool kept failing",
  service_error: "The voice service failed",
  time_limit: "The call reached its time limit",
};
const RECONNECT_MS = 3000;

// One desk per page: the page tracks a single incoming call and a single call at a time.
let incomingCall = null;
let call = null;
let connected = true; // the CallAgent's connection to ACS

function setStatus(text) {
  statusText.textContent = text;
}

// What the page is doing, unless it has lost its connection to ACS.
function showState() {
  if (!connected) setStatus("Disconnected");
  else if (call) setStatus("On a call");
  else if (incomingCall) setStatus("Incoming call");
  else setStatus("Waiting for calls");
}

function when(iso) {
  return new Date(iso).toLocaleString("en-US", {
    timeZone: "America/New_York",
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

// The same card the server draws for a missed handoff.
function card(event) {
  const summary = event.summary;
  const item = element("li", undefined, `card ${summary.urgency}`);
  item.dataset.callId = String(event.callId);
  item.append(element("h3", summary.caller_name || "Unknown caller"));
  const urgency = summary.urgency === "urgent" ? "Urgent" : "Routine";
  item.append(element("p", `${REASONS[summary.reason] || summary.reason} · ${urgency}`, "meta"));
  const facts = element("dl");
  const fact = (term, value) => facts.append(element("dt", term), element("dd", value));
  fact("Call", `#${event.callId}, ${when(event.at)}`);
  if (summary.patient_id !== null) fact("Patient", `#${summary.patient_id}`);
  if (summary.caller_need) fact("Needs", summary.caller_need);
  if (summary.pending_appointment) fact("Appointment in progress", summary.pending_appointment);
  if (summary.what_was_tried.length) {
    const steps = element("ul");
    for (const step of summary.what_was_tried) steps.append(element("li", step));
    const value = element("dd");
    value.append(steps);
    facts.append(element("dt", "The agent tried"), value);
  }
  item.append(facts);
  return item;
}

function showIncoming(event) {
  incomingList.replaceChildren(card(event));
}

function clearIncoming(callId) {
  const shown = incomingList.querySelector(".card");
  if (!shown || (callId !== undefined && shown.dataset.callId !== String(callId))) return;
  incomingList.replaceChildren(element("li", "Nobody is waiting.", "empty"));
  incomingHeading.textContent = "Incoming handoff";
}

function addMissed(event) {
  missedList.querySelector(".empty")?.remove();
  missedList.prepend(card(event));
}

function followEvents() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(`${scheme}://${location.host}/api/front-desk/events`);
  socket.onmessage = (message) => {
    const event = JSON.parse(message.data);
    if (event.type === "ringing") {
      showIncoming(event);
    } else if (event.type === "answered") {
      setStatus("On a call");
    } else if (event.type === "missed") {
      clearIncoming(event.callId);
      addMissed(event);
    }
  };
  socket.onclose = () => setTimeout(followEvents, RECONNECT_MS);
}

function ready() {
  incomingCall = null;
  call = null;
  answerButton.disabled = true;
  hangUpButton.disabled = true;
  showState();
}

async function answer() {
  if (!incomingCall) return;
  answerButton.disabled = true;
  try {
    call = await incomingCall.accept({ audioOptions: { muted: false } });
    incomingCall = null;
    hangUpButton.disabled = false;
    showState();
    // The summary stays on screen while the front desk talks to the caller.
    incomingHeading.textContent = "On the call";
    call.on("stateChanged", () => {
      if (call && call.state === "Disconnected") {
        clearIncoming();
        ready();
      }
    });
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "The call could not be answered.");
    ready();
  }
}

// A VoIP token for the front desk's identity. Tokens last an hour, so the credential asks
// for a new one before each runs out, for as long as the page is open.
async function fetchToken() {
  const response = await fetch("/api/front-desk/token", {
    method: "POST",
    credentials: "same-origin",
  });
  if (!response.ok) {
    throw new Error(`The token request failed (${response.status}).`);
  }
  const { token } = await response.json();
  return token;
}

async function start() {
  followEvents();
  try {
    const credential = new AzureCommunicationTokenCredential({
      token: await fetchToken(),
      tokenRefresher: fetchToken,
      refreshProactively: true,
    });
    const callClient = new CallClient();
    const deviceManager = await callClient.getDeviceManager();
    await deviceManager.askDevicePermission({ audio: true, video: false });
    const callAgent = await callClient.createCallAgent(credential, { displayName: "Front desk" });
    callAgent.on("connectionStateChanged", ({ newValue }) => {
      connected = newValue === "Connected";
      showState();
    });
    connected = callAgent.connectionState !== "Disconnected";
    callAgent.on("incomingCall", ({ incomingCall: ringing }) => {
      incomingCall = ringing;
      answerButton.disabled = false;
      showState();
      ringing.on("callEnded", () => {
        if (incomingCall === ringing) ready();
      });
    });
    ready();
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "The front desk could not start.");
  }
}

answerButton.addEventListener("click", answer);
hangUpButton.addEventListener("click", async () => {
  hangUpButton.disabled = true;
  if (call) await call.hangUp();
});
start();
