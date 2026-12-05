import { requireSession } from './session.js';

const SAMPLE_RATE = 16000;

async function toWav(blob) {
  const context = new AudioContext();
  let samples;
  try {
    const audio = await context.decodeAudioData(await blob.arrayBuffer());
    const frames = Math.floor(audio.duration * SAMPLE_RATE);
    const resampler = new OfflineAudioContext(1, Math.max(1, frames), SAMPLE_RATE);
    const source = resampler.createBufferSource();
    source.buffer = audio;
    source.connect(resampler.destination);
    source.start();
    samples = (await resampler.startRendering()).getChannelData(0);
  } finally {
    await context.close();
  }
  const wav = new ArrayBuffer(44 + samples.length * 2);
  const data = new DataView(wav);
  const writeText = (offset, text) => [...text].forEach((character, index) => data.setUint8(offset + index, character.charCodeAt(0)));
  writeText(0, 'RIFF');
  data.setUint32(4, wav.byteLength - 8, true);
  writeText(8, 'WAVEfmt ');
  data.setUint32(16, 16, true);
  data.setUint16(20, 1, true);
  data.setUint16(22, 1, true);
  data.setUint32(24, SAMPLE_RATE, true);
  data.setUint32(28, SAMPLE_RATE * 2, true);
  data.setUint16(32, 2, true);
  data.setUint16(34, 16, true);
  writeText(36, 'data');
  data.setUint32(40, wav.byteLength - 44, true);
  samples.forEach((sample, index) => {
    const bounded = Math.max(-1, Math.min(1, sample));
    data.setInt16(44 + index * 2, bounded * (bounded < 0 ? 32768 : 32767), true);
  });
  return wav;
}

export async function startListening({ vosk, onTranscript, onEnd, onError }) {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const language = navigator.language || 'en-US';
  if (Recognition?.available && 'processLocally' in Recognition.prototype) {
    const available = await Recognition.available({ langs: [language], processLocally: true }).catch(() => 'unavailable');
    if (available === 'available') {
      const recognition = new Recognition();
      recognition.processLocally = true;
      recognition.lang = language;
      recognition.onresult = (event) => onTranscript(event.results[0][0].transcript);
      recognition.onerror = (event) => onError(new Error(`On-device speech recognition: ${event.error}`));
      recognition.onend = onEnd;
      recognition.start();
      return () => recognition.stop();
    }
  }
  if (!vosk) throw new Error('Install an on-device recognition language pack or enable the local Vosk voice model.');
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) throw new Error('Microphone recording is unavailable in this browser.');
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 }, video: false });
  let recorder;
  try {
    recorder = new MediaRecorder(stream);
    recorder.start();
  } catch (error) {
    stream.getTracks().forEach((track) => track.stop());
    throw error;
  }
  const chunks = [];
  recorder.ondataavailable = (event) => chunks.push(event.data);
  const stop = () => {
    if (recorder.state !== 'inactive') recorder.stop();
  };
  const timer = setTimeout(stop, 85000);
  recorder.onstop = async () => {
    clearTimeout(timer);
    stream.getTracks().forEach((track) => track.stop());
    try {
      const wav = await toWav(new Blob(chunks, { type: recorder.mimeType }));
      const response = await fetch('/api/voice/transcribe', { method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: wav });
      const payload = await response.json();
      requireSession(response, payload);
      if (!response.ok) throw new Error(payload.detail || 'Transcription failed.');
      if (!payload.text) throw new Error('No speech was recognized.');
      onTranscript(payload.text);
    } catch (error) {
      onError(error);
    } finally {
      onEnd();
    }
  };
  recorder.onerror = () => {
    clearTimeout(timer);
    stream.getTracks().forEach((track) => track.stop());
    onError(new Error('Microphone recording failed.'));
    onEnd();
  };
  return stop;
}

let playing;
let pending;

export function stopSpeaking() {
  pending?.abort();
  pending = null;
  playing?.pause();
  playing = null;
  window.speechSynthesis?.cancel();
}

export async function readAloud(content, offlineServer) {
  stopSpeaking();
  const text = content.replace(/```[\s\S]*?```/g, '').replace(/\[([^\]]+)\]\([^\)]+\)/g, '$1').replace(/[*#_`]/g, '').slice(0, 6000).trim();
  if (!text) return;
  const voice = window.speechSynthesis?.getVoices().find(({ localService }) => localService);
  if (voice) {
    for (const sentence of text.match(/[^.!?\n]+[.!?]?/g) || [text]) {
      const utterance = new SpeechSynthesisUtterance(sentence);
      utterance.voice = voice;
      window.speechSynthesis.speak(utterance);
    }
    return;
  }
  if (!offlineServer) throw new Error('No local text-to-speech voice is available.');
  const controller = new AbortController();
  pending = controller;
  try {
    const response = await fetch('/api/voice/speak', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text }), signal: controller.signal
    });
    if (!response.ok) {
      requireSession(response, await response.json().catch(() => ({})));
      throw new Error('Windows could not synthesize speech.');
    }
    const url = URL.createObjectURL(await response.blob());
    if (controller.signal.aborted) {
      URL.revokeObjectURL(url);
      return;
    }
    const audio = new Audio(url);
    audio.addEventListener('ended', () => URL.revokeObjectURL(url), { once: true });
    audio.addEventListener('pause', () => URL.revokeObjectURL(url), { once: true });
    playing = audio;
    await audio.play();
  } finally {
    if (pending === controller) pending = null;
  }
}
