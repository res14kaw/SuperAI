
import { speechText, stopSpeaking, toWav } from './voice.js';

const speechPause = 1100;
const recordingLimit = 55000;
const listenLimit = 20000;

function recordUtterance(stream, analyser, signal) {
  signal.throwIfAborted();
  const recorder = new MediaRecorder(stream);
  const tracks = stream.getAudioTracks();
  const waveform = new Float32Array(analyser.fftSize);
  const chunks = [];
  const start = performance.now();
  let ambient = 0.004;
  let voiceStarted;
  let lastVoice;
  let frame;
  let settled = false;

  return new Promise((resolve, reject) => {
    function finish(error) {
      if (settled) return;
      settled = true;
      cancelAnimationFrame(frame);
      signal.removeEventListener('abort', aborted);
      tracks.forEach((track) => { track.enabled = false; });
      recorder.ondataavailable = recorder.onstop = recorder.onerror = null;
      if (recorder.state !== 'inactive') {
        try { recorder.stop(); } catch { /* The browser can stop the input device first. */ }
      }
      if (error) reject(error);
      else resolve(lastVoice && chunks.length ? new Blob(chunks, { type: recorder.mimeType || chunks[0].type }) : null);
    }

    const aborted = () => finish(signal.reason);
    signal.addEventListener('abort', aborted, { once: true });
    recorder.ondataavailable = (event) => {
      if (event.data.size) chunks.push(event.data);
    };
    recorder.onstop = () => finish();
    recorder.onerror = () => finish(new Error('Microphone recording failed.'));

    function monitor(now) {
      analyser.getFloatTimeDomainData(waveform);
      const volume = Math.sqrt(waveform.reduce((energy, value) => energy + value * value, 0) / waveform.length);
      if (volume >= Math.max(0.012, ambient * 2.8)) {
        voiceStarted ??= now;
        if (lastVoice || now - voiceStarted >= 100) lastVoice = now;
      } else {
        voiceStarted = undefined;
        if (!lastVoice) ambient = Math.max(0.004, ambient * 0.94 + volume * 0.06);
      }
      if (now - start >= recordingLimit || (lastVoice ? now - lastVoice >= speechPause : now - start >= listenLimit)) {
        if (recorder.state !== 'inactive') recorder.stop();
      } else {
        frame = requestAnimationFrame(monitor);
      }
    }

    try {
      tracks.forEach((track) => { track.enabled = true; });
      recorder.start();
      frame = requestAnimationFrame(monitor);
    } catch (error) {
      finish(error);
    }
  });
}

function playBuffer(context, audio, signal) {
  signal.throwIfAborted();
  if (context.state !== 'running') throw new Error('Audio is paused. End and reopen Live Voice to resume.');
  const source = context.createBufferSource();
  source.buffer = audio;
  source.connect(context.destination);

  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => finish(new Error('Speech playback stopped unexpectedly.')), (audio.duration + 8) * 1000);
    const aborted = () => finish(signal.reason);

    function finish(error) {
      clearTimeout(timeout);
      signal.removeEventListener('abort', aborted);
      source.onended = null;
      if (error) {
        try { source.stop(); } catch { /* It may already have stopped. */ }
      }
      source.disconnect();
      if (error) reject(error);
      else resolve();
    }

    signal.addEventListener('abort', aborted, { once: true });
    source.onended = () => finish();
    try { source.start(); } catch (error) { finish(error); }
  });
}

function playLocalVoice(text, voice, signal) {
  signal.throwIfAborted();
  const synth = window.speechSynthesis;
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.voice = voice;

  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => finish(new Error('Local speech stopped unexpectedly.')), 35000);
    const aborted = () => finish(signal.reason);

    function finish(error) {
      clearTimeout(timeout);
      signal.removeEventListener('abort', aborted);
      utterance.onend = utterance.onerror = null;
      if (error) {
        synth.cancel();
        reject(error);
      } else resolve();
    }

    signal.addEventListener('abort', aborted, { once: true });
    utterance.onend = () => finish();
    utterance.onerror = () => finish(new Error('Local speech could not play.'));
    try { synth.speak(utterance); } catch (error) { finish(error); }
  });
}

function* speechParts(text, limit) {
  while (text.length > limit) {
    const split = Math.max(text.lastIndexOf('\n', limit), text.lastIndexOf(' ', limit));
    const end = split > 0 ? split : limit;
    yield text.slice(0, end).trim();
    text = text.slice(end).trimStart();
  }
  if (text) yield text;
}

async function speakReply(text, context, signal, fetchApi, windowsVoice) {
  let useServer = windowsVoice();
  for (const part of speechParts(text, 1200)) {
    if (useServer) {
      let buffer;
      try {
        const response = await fetchApi('/voice/speak', {
          method: 'POST', body: { text: part }, signal: AbortSignal.any([signal, AbortSignal.timeout(120000)])
        });
        buffer = await context.decodeAudioData(await response.arrayBuffer());
      } catch (error) {
        if (signal.aborted || error.name === 'SessionRequired') throw error;
        useServer = false;
      }
      if (buffer) {
        await playBuffer(context, buffer, signal);
        continue;
      }
    }
    const voice = window.speechSynthesis?.getVoices().find(({ localService }) => localService);
    if (!voice) throw new Error('A local text-to-speech voice is unavailable.');
    for (const sentence of speechParts(part, 220)) await playLocalVoice(sentence, voice, signal);
  }
}

export function createLiveVoice({ dialog, phaseNode, stateText, endButton, api, fetchApi, submit, serverSpeech, report }) {
  let session;

  function show(phase, message) {
    phaseNode.dataset.phase = phase;
    if (stateText.textContent !== message) stateText.textContent = message;
  }

  function release(current) {
    if (session !== current) return;
    session = undefined;
    current.controller.abort();
    current.stream?.getTracks().forEach((track) => track.stop());
    current.input?.disconnect();
    if (current.context && current.context.state !== 'closed') void current.context.close().catch(() => {});
  }

  function end() {
    if (session) release(session);
    if (dialog.open) dialog.close();
    show('idle', '');
  }

  function fail(current, error) {
    if (session !== current) return;
    release(current);
    if (error.name === 'AbortError' || error.name === 'SessionRequired') {
      end();
      return;
    }
    const detail = error.name === 'NotAllowedError' || error.name === 'SecurityError'
      ? 'Allow microphone access, then reopen Live Voice.' : error.message;
    show('error', detail || 'Voice conversation stopped. End and reopen to retry.');
  }

  async function converse(current, audioReady, microphone) {
    const { signal } = current.controller;
    const { context } = current;
    const [stream] = await Promise.all([microphone, audioReady]);
    signal.throwIfAborted();
    if (document.hidden) return end();

    const analyser = context.createAnalyser();
    analyser.fftSize = 512;
    current.input = context.createMediaStreamSource(stream);
    current.input.connect(analyser);
    for (const track of stream.getAudioTracks()) {
      track.addEventListener('ended', () => fail(current, new Error('Microphone disconnected.')), { signal });
    }

    while (!signal.aborted) {
      show('listening', 'Listening…');
      const recording = await recordUtterance(stream, analyser, signal);
      if (!recording) continue;
      show('transcribing', 'Transcribing…');
      const wav = await toWav(recording, context);
      signal.throwIfAborted();
      const { text } = await api('/transcribe_mic', {
        method: 'POST', body: new Blob([wav], { type: 'audio/wav' }),
        signal: AbortSignal.any([signal, AbortSignal.timeout(120000)])
      });
      if (typeof text !== 'string' || !text.trim()) continue;
      signal.throwIfAborted();
      show('thinking', 'Preparing a reply…');
      const reply = await submit(text.trim(), signal);
      signal.throwIfAborted();
      if (!reply) throw new Error('The reply stopped before it finished. End and reopen Live Voice to continue.');
      const spoken = speechText(reply);
      if (spoken) {
        show('speaking', 'Speaking…');
        await speakReply(spoken, context, signal, fetchApi, serverSpeech);
      }
    }
  }

  function open() {
    if (dialog.open || session) return;
    try { dialog.showModal(); } catch (error) {
      report(error);
      return;
    }
    show('listening', 'Opening the microphone…');
    const current = { controller: new AbortController() };
    session = current;
    try {
      if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder || !window.AudioContext) {
        throw new Error('Live Voice needs microphone recording on this browser. Open SuperAI locally or over HTTPS.');
      }
      stopSpeaking();
      current.context = new AudioContext();
      // Unlock playback in the same user gesture that opens the session.
      const audioReady = current.context.resume();
      const microphone = navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true }, video: false
      }).then((stream) => {
        if (current.controller.signal.aborted) {
          stream.getTracks().forEach((track) => track.stop());
          current.controller.signal.throwIfAborted();
        }
        current.stream = stream;
        stream.getAudioTracks().forEach((track) => { track.enabled = false; });
        return stream;
      });
      converse(current, audioReady, microphone).catch((error) => fail(current, error));
    } catch (error) {
      fail(current, error);
    }
  }

  endButton.addEventListener('click', end);
  dialog.addEventListener('cancel', (event) => { event.preventDefault(); end(); });
  dialog.addEventListener('close', () => { if (!dialog.open && session) release(session); });
  document.addEventListener('visibilitychange', () => { if (document.hidden && session?.stream) end(); });
  window.addEventListener('pagehide', end);

  return { open, end, get active() { return Boolean(session); } };
}
