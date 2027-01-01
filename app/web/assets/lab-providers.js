// One small adapter per voice provider (AI Setter Lab). Each gets { session, connected, transcript, agentSpeaking, error, ended } and returns { stop }.
// The session comes from our server: it never holds a secret key, only a short-lived call token.
// SDK versions are pinned; they load only when that provider's call starts.
const SDK = {
  retell: 'https://esm.sh/retell-client-js-sdk@3.0.5',
  ultravox: 'https://esm.sh/ultravox-client@0.6.0',
  elevenlabs: 'https://esm.sh/@elevenlabs/client@1.42.1',
};
const wsUrl = path => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${path}`;
const text = v => (typeof v === 'string' ? v : (v && (v.message || v.errorMsg || v.error?.message || v.error?.msg || v.error)) || 'the call failed');

// ---------------------------------------------------------------- 1. Vapi
// No Vapi SDK: through esm.sh its call library hung at "Connecting". We create the web call with
// Vapi's own API (public key only) and join the room with Daily's official script, as the SDK does.
const DAILY = 'https://unpkg.com/@daily-co/daily-js@0.94.0/dist/daily.js';
function loadScript(src, name) {
  if (window[name]) return Promise.resolve(window[name]);
  return new Promise((ok, no) => {
    const s = document.createElement('script');
    s.src = src;
    s.onload = () => (window[name] ? ok(window[name]) : no(new Error('the call library did not load')));
    s.onerror = () => no(new Error('the call library did not load'));
    document.head.appendChild(s);
  });
}
async function vapi(ev) {
  const create = assistant => fetch('https://api.vapi.ai/call/web', {
    method: 'POST',
    headers: { Authorization: `Bearer ${ev.session.public_key}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ assistant }),
  });
  let r = await create(ev.session.assistant);
  let web = await r.json().catch(() => ({}));
  if (!r.ok && ev.session.assistant.voice?.model !== 'eleven_flash_v2_5') {   // newest voice model refused: the fast one
    r = await create({ ...ev.session.assistant, voice: { ...ev.session.assistant.voice, model: 'eleven_flash_v2_5' } });
    web = await r.json().catch(() => ({}));
  }
  if (!r.ok || !web.webCallUrl) throw new Error(`Vapi answered ${r.status}: ${text(web)}`);
  const Daily = await loadScript(DAILY, 'Daily');
  const call = Daily.createCallObject({ audioSource: true, videoSource: false });
  const players = {};
  let started = false, done = false, n = 0;
  const finish = () => {
    if (done) return;
    done = true;
    Object.values(players).forEach(a => a.remove());
    call.destroy().catch(() => {});
    ev.ended();
  };
  call.on('left-meeting', finish);
  call.on('error', e => ev.error(String(text(e))));
  call.on('participant-joined', e => {
    if (!e?.participant || e.participant.local) return;
    call.updateParticipant(e.participant.session_id, { setSubscribedTracks: { audio: true, video: false } });
  });
  call.on('participant-left', e => {
    const id = e?.participant?.session_id;
    if (players[id]) { players[id].remove(); delete players[id]; }
  });
  call.on('track-started', async e => {
    const p = e?.participant;
    if (!p || p.local || p.user_name !== 'Vapi Speaker' || e.track.kind !== 'audio') return;
    players[p.session_id]?.remove();
    const a = document.createElement('audio');
    a.autoplay = true;
    a.srcObject = new MediaStream([e.track]);
    document.body.appendChild(a);
    players[p.session_id] = a;
    try { await a.play(); } catch { ev.error('The browser blocked the sound: click the page and press Start again.'); }
    call.sendAppMessage('playable');   // Vapi waits for this before the agent speaks
  });
  call.on('app-message', e => {
    if (!e) return;
    if (e.data === 'listening') { if (!started) { started = true; ev.connected(); } return; }
    let m;
    try { m = typeof e.data === 'string' ? JSON.parse(e.data) : e.data; } catch { return; }
    if (!m || typeof m !== 'object') return;
    if (m.type === 'transcript') {
      const role = m.role === 'assistant' ? 'agent' : 'user';
      const final = m.transcriptType === 'final';
      ev.transcript(role, m.transcript, final, `${role}-${n}`);
      if (final) n += 1;
    } else if (m.type === 'speech-update' && m.role === 'assistant') {
      ev.agentSpeaking(m.status === 'started');
    } else if (m.type === 'status-update' && m.status === 'ended') {
      call.leave().catch(finish);
    }
  });
  const token = web.transport?.callToken;
  await call.join({ url: web.webCallUrl, ...(token ? { token } : {}), subscribeToTracksAutomatically: false });
  return { stop: () => call.leave().catch(finish) };
}

// ---------------------------------------------------------------- 2. Retell (voice through its SDK, live words through our server)
async function retell(ev) {
  const { RetellWebClient } = await import(SDK.retell);
  const client = new RetellWebClient();
  let words = null, quiet = 0, talking = false;
  client.on('call_started', ev.connected);
  client.on('call_ended', ev.ended);
  client.on('error', e => ev.error(String(text(e))));
  // The SDK has no "agent is speaking" event: the agent's own sound level says it.
  client.on('audio', samples => {
    let sum = 0;
    for (let i = 0; i < samples.length; i += 4) sum += samples[i] * samples[i];
    const loud = Math.sqrt(sum / (samples.length / 4 || 1)) > 0.012;
    if (loud) { quiet = 0; if (!talking) { talking = true; ev.agentSpeaking(true); } }
    else if (talking && (quiet += samples.length) > 14000) { talking = false; ev.agentSpeaking(false); }
  });
  const s = ev.session;
  await client.startCall({ callId: s.call_id, accessToken: s.access_token, transport: s.transport, iceServers: s.ice_servers, emitRawAudioSamples: true });
  try {
    words = new WebSocket(wsUrl(s.words));
    words.onmessage = e => {
      let m;
      try { m = JSON.parse(e.data); } catch { return; }
      const list = Object.values(m).find(v => Array.isArray(v) && v.length && typeof v[0] === 'object' && 'content' in v[0]) || (m.content && m.role ? [m] : []);
      list.forEach((t, i) => { if (t.role === 'agent' || t.role === 'user') ev.transcript(t.role, t.content, true, `r-${t.id ?? i}`); });
    };
  } catch { /* the call works without the words */ }
  return { stop: () => { try { words && words.close(); } catch { /* closed */ } client.stopCall(); } };
}

// ---------------------------------------------------------------- 3. Ultravox
async function ultravox(ev) {
  const { UltravoxSession } = await import(SDK.ultravox);
  const s = new UltravoxSession();
  let live = false;
  s.addEventListener('status', () => {
    const st = s.status;
    if (!live && ['idle', 'listening', 'thinking', 'speaking'].includes(st)) { live = true; ev.connected(); }
    if (live) ev.agentSpeaking(st === 'speaking');
    if (live && st === 'disconnected') ev.ended();
  });
  s.addEventListener('transcripts', () => {
    for (const t of s.transcripts) ev.transcript(t.speaker === 'agent' ? 'agent' : 'user', t.text, t.isFinal, `u-${t.speaker}-${t.ordinal}`);
  });
  s.addEventListener('error', e => ev.error(String(text(e.error))));
  s.joinCall(ev.session.join_url);
  return { stop: () => s.leaveCall() };
}

// ---------------------------------------------------------------- 4. ElevenLabs Agents
async function elevenlabs(ev) {
  const { Conversation } = await import(SDK.elevenlabs);
  let n = 0;
  const conv = await Conversation.startSession({
    conversationToken: ev.session.token,
    overrides: { agent: { firstMessage: ev.session.first_message, language: ev.session.language } },
    onConnect: ev.connected,
    onDisconnect: d => (d && d.reason === 'error' ? ev.error(String(d.message || 'the call dropped')) : ev.ended()),
    onMessage: m => { n += 1; ev.transcript((m.role || m.source) === 'user' ? 'user' : 'agent', m.message, true, `e-${n}`); },
    onModeChange: m => ev.agentSpeaking(m.mode === 'speaking'),
    onError: message => ev.error(String(text(message))),
  });
  return { stop: () => conv.endSession() };
}

// ---------------------------------------------------------------- 5. Deepgram Voice Agent (raw sound over a socket through our server)
const WORKLET = `class Mic extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0][0];
    if (ch) { const out = new Int16Array(ch.length); for (let i = 0; i < ch.length; i++) { const v = Math.max(-1, Math.min(1, ch[i])); out[i] = v < 0 ? v * 0x8000 : v * 0x7fff; } this.port.postMessage(out.buffer, [out.buffer]); }
    return true;
  }
}
registerProcessor('lab-mic', Mic);`;

async function deepgram(ev) {
  const { socket, input_rate: inRate, output_rate: outRate } = ev.session;
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
  const mic = new AudioContext({ sampleRate: inRate });
  const out = new AudioContext({ sampleRate: outRate });
  await mic.audioWorklet.addModule(URL.createObjectURL(new Blob([WORKLET], { type: 'application/javascript' })));
  const node = new AudioWorkletNode(mic, 'lab-mic');
  mic.createMediaStreamSource(stream).connect(node);
  const ws = new WebSocket(wsUrl(socket));
  ws.binaryType = 'arraybuffer';
  let ready = false, closed = false, next = 0, playing = [], talkTimer = 0, n = 0;
  node.port.onmessage = e => { if (ready && ws.readyState === 1) ws.send(e.data); };

  const hush = () => {   // the caller spoke: drop what the agent still had to say
    playing.forEach(src => { try { src.stop(); } catch { /* done */ } });
    playing = [];
    next = 0;
    clearTimeout(talkTimer);
    ev.agentSpeaking(false);
  };
  const play = buf => {
    const pcm = new Int16Array(buf);
    if (!pcm.length) return;
    const audio = out.createBuffer(1, pcm.length, outRate);
    const ch = audio.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 0x8000;
    const src = out.createBufferSource();
    src.buffer = audio;
    src.connect(out.destination);
    next = Math.max(next, out.currentTime + 0.03);
    src.start(next);
    next += audio.duration;
    playing.push(src);
    src.onended = () => { playing = playing.filter(x => x !== src); };
    ev.agentSpeaking(true);
    clearTimeout(talkTimer);
    talkTimer = setTimeout(() => ev.agentSpeaking(false), Math.max(0, (next - out.currentTime) * 1000) + 120);
  };

  ws.onmessage = e => {
    if (typeof e.data !== 'string') return play(e.data);
    let m;
    try { m = JSON.parse(e.data); } catch { return; }
    if (m.type === 'SettingsApplied') { ready = true; ev.connected(); }
    else if (m.type === 'ConversationText') { n += 1; ev.transcript(m.role === 'user' ? 'user' : 'agent', m.content, true, `d-${n}`); }
    else if (m.type === 'UserStartedSpeaking') hush();
    else if (m.type === 'LabNote') ev.transcript('agent', `(${m.description})`, true, 'd-note');
    else if (m.type === 'Error') ev.error(String(m.description || 'the provider reported an error'));
  };
  ws.onclose = () => { if (!closed) ev.ended(); };
  ws.onerror = () => { if (!ready && !closed) ev.error('the connection could not be opened'); };
  return {
    stop: () => {
      closed = true;
      hush();
      try { ws.close(); } catch { /* closed */ }
      stream.getTracks().forEach(t => t.stop());
      mic.close().catch(() => {});
      out.close().catch(() => {});
    },
  };
}

// ---------------------------------------------------------------- 6. OpenAI Realtime (WebRTC with a one-minute client secret)
async function openai(ev) {
  const pc = new RTCPeerConnection();
  const audio = new Audio();
  audio.autoplay = true;
  pc.ontrack = e => { audio.srcObject = e.streams[0]; };
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  pc.addTrack(stream.getTracks()[0], stream);
  const dc = pc.createDataChannel('oai-events');
  const parts = new Map();
  let closed = false;
  dc.onopen = () => {
    ev.connected();
    // the same opening line as every other provider
    dc.send(JSON.stringify({ type: 'response.create', response: { instructions: `Start the call. Say exactly this and nothing else: "${ev.session.opening}"` } }));
  };
  dc.onmessage = e => {
    let m;
    try { m = JSON.parse(e.data); } catch { return; }
    const id = m.item_id || m.response_id || '';
    if (m.type === 'response.output_audio_transcript.delta') { parts.set(id, (parts.get(id) || '') + (m.delta || '')); ev.transcript('agent', parts.get(id), false, `a-${id}`); }
    else if (m.type === 'response.output_audio_transcript.done') ev.transcript('agent', m.transcript || parts.get(id), true, `a-${id}`);
    else if (m.type === 'conversation.item.input_audio_transcription.delta') { parts.set('u' + id, (parts.get('u' + id) || '') + (m.delta || '')); ev.transcript('user', parts.get('u' + id), false, `u-${id}`); }
    else if (m.type === 'conversation.item.input_audio_transcription.completed') ev.transcript('user', m.transcript, true, `u-${id}`);
    else if (m.type === 'output_audio_buffer.started') ev.agentSpeaking(true);
    else if (m.type === 'output_audio_buffer.stopped' || m.type === 'output_audio_buffer.cleared') ev.agentSpeaking(false);
    else if (m.type === 'response.function_call_arguments.done') runTool(m);
    else if (m.type === 'error') ev.error(String((m.error && m.error.message) || 'OpenAI reported an error'));
  };
  // the calendar tools: the page passes the call to our server and gives the answer back to the model
  const runTool = async m => {
    let args = {};
    try { args = JSON.parse(m.arguments || '{}'); } catch { /* empty */ }
    let output = 'The calendar did not answer. Offer to send the invite over.';
    try {
      const r = await fetch('/lab/api/tool/' + encodeURIComponent(m.name), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ arguments: args }) });
      if (r.ok) output = (await r.json()).result || output;
    } catch { /* keep the fallback */ }
    if (dc.readyState !== 'open') return;
    dc.send(JSON.stringify({ type: 'conversation.item.create', item: { type: 'function_call_output', call_id: m.call_id, output } }));
    dc.send(JSON.stringify({ type: 'response.create' }));
  };
  pc.onconnectionstatechange = () => { if (!closed && ['failed', 'closed', 'disconnected'].includes(pc.connectionState)) ev.ended(); };
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  const r = await fetch(ev.session.url, { method: 'POST', body: offer.sdp, headers: { Authorization: `Bearer ${ev.session.client_secret}`, 'Content-Type': 'application/sdp' } });
  if (!r.ok) { stream.getTracks().forEach(t => t.stop()); pc.close(); throw new Error(`OpenAI did not accept the call (${r.status}).`); }
  await pc.setRemoteDescription({ type: 'answer', sdp: await r.text() });
  return {
    stop: () => {
      closed = true;
      try { dc.close(); } catch { /* closed */ }
      stream.getTracks().forEach(t => t.stop());
      pc.close();
      audio.srcObject = null;
    },
  };
}

// Gemini Live runs through this server and speaks to the page exactly like the Deepgram socket.
export const adapters = { vapi, retell, ultravox, elevenlabs, deepgram, openai, gemini: deepgram };
