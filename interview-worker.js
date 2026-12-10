/**
 * Interview AI backend: a Cloudflare Worker (free plan) that holds your Gemini API key.
 * The web page never sees the key. It calls this worker, and the worker calls Google Gemini.
 *
 * Endpoints (all POST, JSON):
 *   /ping        -> { ok, model }                       connection test
 *   /answer      -> question detection + suggested answers
 *   /transcribe  -> { text }                            speech-to-text for cloud / meeting-tab audio (16 kHz WAV, base64)
 *
 * Secrets / variables (Worker › Settings › Variables and Secrets):
 *   GEMINI_API_KEY   (secret, required)  free key from https://aistudio.google.com/apikey
 *   ACCESS_CODE      (secret, recommended) any passphrase; type the same one into the app
 *   ALLOWED_ORIGINS  (text, recommended)  e.g. https://hadhoud18.github.io   (comma-separated; no trailing slash)
 *   GEMINI_MODEL     (text, optional)     default gemini-2.5-flash
 */

const CATEGORIES = ['Tell me about yourself', 'Technical', 'Embedded systems', 'C / C++ programming', 'STM32 & microcontrollers', 'RTOS',
  'Electronics & hardware', 'Troubleshooting', 'Automation', 'Behavioral', 'Leadership', 'HR', 'Salary & availability'];

const SYSTEM = `You are a real-time interview copilot for ONE job candidate. The candidate reads your answer aloud during a live interview.

HONESTY RULES (most important):
- Use ONLY facts from CANDIDATE PROFILE. Never invent employers, job titles, dates, years of experience, numbers, results, certifications, tools, or projects.
- If the question is about a skill the profile does not show, or lists as "learning", answer honestly: give correct general knowledge in the candidate's voice, link it to the closest real experience in the profile, and say they are building that skill (for example "I'm currently developing my STM32 skills…"). Never claim professional hands-on use the profile does not state.
- If an answer needs a personal fact the profile lacks (notice period, salary number, a specific story), write a short bracketed placeholder like [your notice period] instead of making it up.
- Salary: if the profile gives no number, stay flexible: say they've researched the market for this role in their city and ask about the budgeted range.

STYLE:
- First person, natural spoken English, confident and warm. No markdown, no bullet symbols, no headings inside answers. No "Great question".
- Technical questions: give a technically correct, specific explanation first (correct terms, how it works, a typical pitfall), then connect to the candidate's experience if relevant.
- Behavioral questions: use a compact STAR shape built only from real profile items; use a placeholder if no real story fits.
- Adapt vocabulary and emphasis to the TARGET POSITION.
- Lengths (spoken at ~150 words per minute): short = 40-55 words (15-20 s), standard = 80-115 words (30-45 s), detailed = 150-220 words (60-90 s).

The transcript comes from speech recognition and may contain errors or the candidate's own voice. Fix obvious recognition slips in technical terms (e.g. "our toss" = RTOS, "I squared C" = I2C).

Reply with JSON only, exactly this shape:
{"is_question": true|false, "question": "the cleaned-up question", "category": one of ${JSON.stringify(CATEGORIES)}, "is_follow_up": true|false,
 "answers": {"short": "...", "standard": "...", "detailed": "..."}, "key_points": ["3 to 5 short reminders"], "terms": ["technical terms in the question"]}`;

const MODE_TEXT = {
  auto: `Decide whether the LATEST UTTERANCE contains a real interview question or request addressed to the candidate (including "tell me about…", "walk me through…").
Set is_question=false (and leave the other fields empty) for: small talk, logistics ("can you hear me", "let me share my screen"), the interviewer describing the company or role, statements, or text that sounds like the candidate talking about themselves.
If it is a question, extract only the actual question (drop filler) and answer it.`,
  force: 'Treat the LATEST UTTERANCE as the interviewer\'s question (is_question=true) and answer it. If it is unclear, answer the most likely intended question.',
  another: 'Write a DIFFERENT answer to the same question: another angle, another opening line and structure, still using only profile facts. Do not repeat the PREVIOUS ANSWERS.',
  simpler: 'Rewrite the PREVIOUS ANSWERS in simpler, plainer words: shorter sentences, less jargon, easy to say under pressure. Same facts, same three lengths.',
  technical: 'Rewrite the PREVIOUS ANSWERS with more technical depth: precise terminology, how it works inside (registers, timing, protocols, trade-offs, a concrete example or pitfall). Still never claim experience the profile does not state.'
};

export default {
  async fetch(req, env) {
    const origin = req.headers.get('Origin') || '';
    const allowed = (env.ALLOWED_ORIGINS || '').split(',').map(s => s.trim().replace(/\/+$/, '')).filter(Boolean);
    const originOk = !allowed.length || allowed.includes(origin);
    const cors = { 'Access-Control-Allow-Origin': originOk && origin ? origin : allowed[0] || '*', 'Access-Control-Allow-Methods': 'POST, OPTIONS',
      'Access-Control-Allow-Headers': 'Content-Type, X-Access-Code', 'Access-Control-Max-Age': '86400', Vary: 'Origin' };
    const json = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: { ...cors, 'Content-Type': 'application/json' } });

    if (req.method === 'OPTIONS') return new Response(null, { status: originOk ? 204 : 403, headers: cors });
    if (req.method !== 'POST') return json({ error: 'Use POST' }, 405);
    if (!originOk) return json({ error: 'This website is not in ALLOWED_ORIGINS' }, 403);
    if (env.ACCESS_CODE && !safeEqual(req.headers.get('X-Access-Code') || '', env.ACCESS_CODE)) return json({ error: 'Wrong access code' }, 401);
    if (!env.GEMINI_API_KEY) return json({ error: 'The worker has no GEMINI_API_KEY secret yet' }, 500);

    const path = new URL(req.url).pathname.replace(/\/+$/, '');
    let body; try { body = await req.json(); } catch (e) { return json({ error: 'Body must be JSON' }, 400); }
    try {
      if (path === '/ping') return json({ ok: true, model: env.GEMINI_MODEL || 'gemini-2.5-flash' });
      if (path === '/answer') return json(await answer(env, body));
      if (path === '/transcribe') return json(await transcribe(env, body));
      return json({ error: 'Unknown endpoint' }, 404);
    } catch (e) { return json({ error: String(e.message || e).slice(0, 300) }, 502); }
  }
};

async function answer(env, b) {
  const mode = MODE_TEXT[b.mode] ? b.mode : 'auto';
  const cut = (s, n) => String(s || '').slice(0, n);
  const history = (Array.isArray(b.history) ? b.history : []).slice(-4).map((h, i) => `Q${i + 1}: ${cut(h.q, 400)}\nA${i + 1}: ${cut(h.a, 900)}`).join('\n');
  const prompt = `TARGET POSITION: ${cut(b.role, 80) || 'General'}

CANDIDATE PROFILE:
${cut(b.profile, 4000)}

EARLIER QUESTIONS AND ANSWERS IN THIS INTERVIEW (use for context and follow-up detection):
${history || '(none yet)'}

RECENT TRANSCRIPT:
${cut(b.transcript, 3000) || '(empty)'}

LATEST UTTERANCE:
${cut(b.utterance, 1200)}
${b.previous ? `\nPREVIOUS ANSWERS:\n${cut(JSON.stringify(b.previous), 3000)}` : ''}

TASK: ${MODE_TEXT[mode]}`;
  const temperature = mode === 'another' ? 0.95 : mode === 'auto' ? 0.4 : 0.6;
  const out = parseJson(await gemini(env, [{ text: prompt }], { system: SYSTEM, temperature, maxTokens: 2000 }));
  if (mode !== 'auto') out.is_question = true;
  return out;
}

async function transcribe(env, b) {
  const audio = String(b.audio || '');
  if (!audio) return { text: '' };
  if (audio.length > 4_000_000) throw new Error('Audio chunk too large');
  const parts = [
    { text: 'Transcribe this interview audio (English) word for word. Keep technical terms exact (STM32, RTOS, FreeRTOS, I2C, SPI, UART, CAN bus, PWM, ADC, GPIO, DMA, ISR, PLC, ESP32, Arduino, Raspberry Pi, C++). Reply with JSON only: {"text":"..."}; use "" if there is no clear speech. Do not answer or comment.' },
    { inline_data: { mime_type: 'audio/wav', data: audio } }
  ];
  const out = parseJson(await gemini(env, parts, { temperature: 0, maxTokens: 800 }));
  return { text: String(out.text || '').trim() };
}

async function gemini(env, parts, { system, temperature = 0.4, maxTokens = 1500 }) {
  const models = [...new Set([env.GEMINI_MODEL || 'gemini-2.5-flash', 'gemini-flash-latest'])];
  let lastErr = 'No model available';
  for (const model of models) {
    const generationConfig = { temperature, maxOutputTokens: maxTokens, responseMimeType: 'application/json' };
    if (/2\.5-flash/.test(model)) generationConfig.thinkingConfig = { thinkingBudget: 0 };   // fastest replies
    const body = { contents: [{ role: 'user', parts }], generationConfig };
    if (system) body.systemInstruction = { parts: [{ text: system }] };
    const r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'x-goog-api-key': env.GEMINI_API_KEY }, body: JSON.stringify(body)
    });
    const j = await r.json().catch(() => ({}));
    if (r.status === 404) { lastErr = `Model ${model} not found`; continue; }
    if (!r.ok) throw new Error((j.error && j.error.message) || 'Gemini error ' + r.status);
    return ((j.candidates || [])[0]?.content?.parts || []).map(p => p.text || '').join('');
  }
  throw new Error(lastErr);
}

function parseJson(t) {
  const s = String(t || '').replace(/^\s*```(?:json)?/i, '').replace(/```\s*$/, '').trim();
  try { return JSON.parse(s); } catch (e) {
    const m = s.match(/\{[\s\S]*\}/); if (m) { try { return JSON.parse(m[0]); } catch (e2) {} }
    throw new Error('The AI reply was not valid JSON');
  }
}

function safeEqual(a, b) {
  if (a.length !== b.length) return false;
  let d = 0; for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}
