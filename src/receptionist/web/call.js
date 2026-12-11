// The call page: places a browser call to the receptionist through Azure Communication
// Services and shows the live transcript. No build step: the ACS Calling SDK is loaded as an
// ES module from a CDN, pinned to exact versions.
import { CallClient } from "https://cdn.jsdelivr.net/npm/@azure/communication-calling@1.46.1/+esm";
import { AzureCommunicationTokenCredential } from "https://cdn.jsdelivr.net/npm/@azure/communication-common@2.5.0/+esm";

const callButton = document.getElementById("call");
const hangUpButton = document.getElementById("hang-up");
const statusText = document.getElementById("status");
const transcript = document.getElementById("transcript");

let callAgent = null;
let call = null;
let feed = null;

function setStatus(text) {
  statusText.textContent = text;
}

function addLine(speaker, text) {
  const line = document.createElement("p");
  const who = document.createElement("span");
  who.className = "speaker";
  who.textContent = speaker === "agent" ? "Receptionist:" : "You:";
  line.append(who, document.createTextNode(text));
  transcript.append(line);
  transcript.scrollTop = transcript.scrollHeight;
}

function followTranscript(callerId) {
  feed = new EventSource(`/api/transcript?caller=${encodeURIComponent(callerId)}`);
  feed.onmessage = (event) => {
    const line = JSON.parse(event.data);
    addLine(line.speaker, line.text);
  };
  feed.addEventListener("end", () => feed.close());
}

async function finish() {
  if (feed) {
    feed.close();
    feed = null;
  }
  if (callAgent) {
    await callAgent.dispose();
    callAgent = null;
  }
  call = null;
  callButton.disabled = false;
  hangUpButton.disabled = true;
}

async function placeCall() {
  callButton.disabled = true;
  transcript.replaceChildren();
  setStatus("Connecting...");
  try {
    const response = await fetch("/api/token", { method: "POST", credentials: "same-origin" });
    if (!response.ok) {
      throw new Error(`The token request failed (${response.status}).`);
    }
    const { token, userId, targetId } = await response.json();
    followTranscript(userId);

    const callClient = new CallClient();
    const deviceManager = await callClient.getDeviceManager();
    await deviceManager.askDevicePermission({ audio: true, video: false });
    callAgent = await callClient.createCallAgent(new AzureCommunicationTokenCredential(token), {
      displayName: "Browser caller",
    });
    call = callAgent.startCall([{ communicationUserId: targetId }], {
      audioOptions: { muted: false },
    });
    hangUpButton.disabled = false;
    call.on("stateChanged", async () => {
      setStatus(call ? call.state : "Ended");
      if (call && call.state === "Disconnected") {
        setStatus("Call ended");
        await finish();
      }
    });
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "The call could not start.");
    await finish();
  }
}

callButton.addEventListener("click", placeCall);
hangUpButton.addEventListener("click", async () => {
  hangUpButton.disabled = true;
  if (call) {
    await call.hangUp();
  }
});
