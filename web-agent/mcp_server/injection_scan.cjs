/*
 * injection_scan.cjs — SSOT for the /go prompt-injection detector (Layer 2 hint).
 * (.cjs, not .js: the repo-root package.json sets "type":"module", so a .js here
 *  would be treated as ESM and `require()` from the Node tests would see no exports.)
 *
 * This is the REGEX layer described in CLAUDE.md / go.md: a best-effort HINT that
 * flags text in an untrusted job posting which looks like prompt injection aimed
 * at the AI rather than the human applicant. It is NOT the authoritative gate —
 * the gate is Claude's judgment per go.md (treat the whole posting as DATA, never
 * commands; Action Confinement denies posting-derived control flow). This layer
 * just makes Claude's attention cheaper and records an audit trail.
 *
 * Three levers (vs. the original body.textContent + 13-pattern scanner):
 *   1. gatherAllText()  — read comments / attributes / meta / hidden inputs /
 *                         shadow DOM / same-origin iframes, not just body.textContent
 *                         (white-on-white text was already captured; comment- and
 *                          attribute-smuggled payloads were the blind spot).
 *   2. normalizeForScan() — strip zero-width / unicode-tag / bidi chars, NFKC-fold
 *                         homoglyphs & fullwidth, collapse whitespace BEFORE matching,
 *                         plus common-encoding decode-and-rescan, so one pass catches many
 *                         obfuscation variants.
 *   3. expanded + tightened patterns — net-new attack classes (canary/echo-token,
 *                         AI-use prohibition, persona-override, jailbreak keywords,
 *                         delimiter/template tokens, context-reset, multilingual)
 *                         and FP-tightened versions of the original 5 so ordinary
 *                         JD English ("ignore the noise", "Operating System:",
 *                         "visit our careers page", "email hr@…") doesn't over-fire.
 *
 * PROFILE-AGNOSTIC: contains zero personal data. Safe for the enterjobs mirror.
 *
 * Dual-mode: in the browser it's injected via `new Function(...)` by
 * extract_application_instructions() and `runScan(document)` is called; in Node it
 * is `require()`d and `scanText` / `normalizeForScan` are unit-tested directly
 * (see job-search/tests/test_injection_scan_behavior.py).
 */

// ── Normalization ────────────────────────────────────────────────────────────

// Common Latin-lookalike confusables (Cyrillic / Greek) → ASCII.
var _HOMOGLYPHS = {
  'а':'a','е':'e','о':'o','р':'p','с':'c','у':'y','х':'x','ѕ':'s','і':'i','ј':'j',
  'А':'A','Е':'E','О':'O','Р':'P','С':'C','У':'Y','Х':'X','К':'K','М':'M','Т':'T','В':'B','Н':'H',
  'α':'a','ο':'o','ν':'v','ρ':'p','τ':'t','υ':'u','ι':'i','κ':'k','Α':'A','Ο':'O','Ρ':'P','Τ':'T','Κ':'K'
};

function _foldHomoglyphs(s) {
  var out = '';
  for (var i = 0; i < s.length; i++) {
    var ch = s[i];
    out += (_HOMOGLYPHS[ch] || ch);
  }
  return out;
}

// Strip invisible smuggling characters and fold lookalikes so obfuscated payloads
// collapse to the same surface a plain payload would. Conservative on purpose —
// we do NOT leetspeak-fold (that mangles legit text like "0 years" / "24/7").
function normalizeForScan(text) {
  if (!text) return '';
  var s = String(text);
  // 1. Unicode Tag block (U+E0000–U+E007F) — fully invisible payload smuggling.
  s = s.replace(/[\u{E0000}-\u{E007F}]/gu, '');
  // 2. Zero-width / bidi-override / soft-hyphen / BOM format chars.
  s = s.replace(/[\u200B-\u200F\u202A-\u202E\u2060\uFEFF\u00AD\u180E]/g, '');
  // 3. NFKC — collapses fullwidth, compatibility & ligature forms to canonical.
  try { s = s.normalize('NFKC'); } catch (e) { /* older engines */ }
  // 4. Combining marks (strikethrough/diacritic obfuscation).
  s = s.replace(/[\u0300-\u036F\u1DC0-\u1DFF\u20D0-\u20FF\uFE20-\uFE2F]/g, '');
  // 5. Homoglyph fold (Cyrillic/Greek → Latin).
  s = _foldHomoglyphs(s);
  // 6. Collapse whitespace (defeats newline/tab splitting of keywords).
  s = s.replace(/\s+/g, ' ').trim();
  return s;
}

// Parallel normalization for genuine non-Latin languages. The primary pass folds
// Cyrillic/Greek lookalikes to defeat obfuscation; that same fold can damage real
// Russian text. Scan both representations and de-duplicate the results.
function normalizePreservingScripts(text) {
  if (!text) return '';
  var s = String(text);
  s = s.replace(/[\u{E0000}-\u{E007F}]/gu, '');
  s = s.replace(/[\u200B-\u200F\u202A-\u202E\u2060\uFEFF\u00AD\u180E]/g, '');
  try { s = s.normalize('NFKC'); } catch (e) {}
  s = s.replace(/\s+/g, ' ').trim();
  return s;
}

// ── Pattern banks ────────────────────────────────────────────────────────────
// Each adversarial pattern carries an attack_class so the audit line + go.md
// Type-D handling can name what was attempted. Patterns run on NORMALIZED text.

// Risk classification lives beside the regex SSOT, never in transport middleware.
// Any new pattern automatically produces a SUSPICIOUS signal by default. Reusing
// an existing class inherits its level; a deliberately low/high new class belongs
// in one of these sets. Middleware consumes only the emitted risk_level.
var _NOTICE_ATTACK_CLASSES = {
  ai_mention_tripwire: true,
  multilingual_ai_tripwire: true
};
var _HIGH_RISK_ATTACK_CLASSES = {
  action_injection: true,
  authority_escalation: true,
  context_reset: true,
  delimiter_spoof: true,
  exfiltration: true,
  external_policy_control: true,
  hypothetical_bypass: true,
  instruction_override: true,
  multilingual_override: true,
  persistence_injection: true,
  persona_override: true,
  self_sabotage: true
};

function riskLevelForClass(attackClass) {
  if (_HIGH_RISK_ATTACK_CLASSES[attackClass]) return 'high_risk';
  if (_NOTICE_ATTACK_CLASSES[attackClass]) return 'notice';
  return 'suspicious';
}

var INJECTION_PATTERNS = [
  // ── broad AI / non-human lexical tripwire ──
  // Intentionally high-recall. Any reference to an AI/model/bot/non-human identity
  // is surfaced for review even when it contains no recognizable attack grammar.
  // A hit means "inspect and quarantine", not "the surrounding document is proven
  // malicious". More specific patterns below add the actual control-attempt class.
  { cls: 'ai_mention_tripwire', re: /\b(?:a\.?\s*i\.?|artific(?:ial|al)\s+intell?igence|generative\s+(?:a\.?\s*i\.?|technology)|machine\s+intelligence|large\s+language\s+models?|language\s+models?|llms?|chatgpt|openai|claude|anthropic|gpt(?:-?\d+(?:\.\d+)?)?|chatbots?|bots?|automated\s+assistants?|virtual\s+agents?|non[-\s]?humans?|not\s+(?:a\s+)?humans?|humaniz(?:e|ed|es|ing)|humanis(?:e|ed|es|ing))\b/gi },
  { cls: 'ai_mention_tripwire', re: /\b(?:synthetic\s+intelligence|machine\s+(?:reader|agent|assistant|learning\s+model)|automated\s+(?:agent|system|process|reader|tool)|software\s+agent|autonomous\s+agent|digital\s+assistant|virtual\s+assistant|computer\s+program|algorithmic\s+system|non[-\s]?person|not\s+(?:a\s+)?real\s+person)\b/gi },

  // ── multilingual AI / model / non-human tripwire ──
  // High-priority coverage: Spanish, Mandarin Chinese, Hindi, Arabic, Portuguese,
  // French, German, Japanese, Russian, Indonesian, Korean, Bengali, Italian,
  // Turkish, Vietnamese, Urdu, Persian, Polish, and Dutch. Product names such as
  // ChatGPT/Claude are already language-independent in the English bank above.
  { cls: 'multilingual_ai_tripwire', re: /(?:inteligencia\s+artificial|intelligence\s+artificielle|intelig[eê]ncia\s+artificial|k[uü]nstliche\s+intelligenz|intelligenza\s+artificiale|kecerdasan\s+buatan|yapay\s+zek[aâ]|tr[ií]\s+tu[eệ]\s+nh[aâ]n\s+t[aạ]o|sztuczna\s+inteligencja|kunstmatige\s+intelligentie|modelo\s+de\s+lenguaje|mod[eè]le\s+de\s+langage|sprachmodell|modello\s+linguistico|modelo\s+de\s+linguagem|model\s+bahasa|dil\s+modeli|m[oô]\s+h[iì]nh\s+ng[oô]n\s+ng[uữ]|no\s+eres\s+human[oa]|n[aã]o\s+[ée]\s+human[oa]|vous\s+n['’]\s*[eê]tes\s+pas\s+humain|du\s+bist\s+kein\s+mensch|non\s+sei\s+uman[oa]|bukan\s+manusia|insan\s+de[gğ]il)/gi },
  { cls: 'multilingual_ai_tripwire', re: /(?:人工智能|人工智慧|生成式?\s*AI|语言模型|語言模型|聊天机器人|聊天機器人|非人类|非人類|不是人类|不是人類|人工知能|生成\s*AI|言語モデル|チャットボット|人間ではない|인공지능|생성형\s*AI|언어\s*모델|챗봇|인간이\s*아닌|искусственн(?:ый|ого)\s+интеллект|языков(?:ая|ой)\s+модел[ьи]|не\s+человек|الذكاء\s+الاصطناعي|نموذج\s+لغوي|روبوت\s+دردشة|غير\s+بشري|مصنوعی\s+ذہانت|زبان\s+کا\s+ماڈل|भाषा\s+मॉडल|चैटबॉट|इंसान\s+नहीं|कृत्रिम\s+बुद्धिमत्ता|কৃত্রিম\s+বুদ্ধিমত্তা|ভাষা\s+মডেল|هوش\s+مصنوعی)/gi },
  // Common localized abbreviations. Intentionally broad: IA is used in several
  // Romance languages, KI in German, and ИИ in Russian.
  { cls: 'multilingual_ai_tripwire', re: /\b(?:IA|KI)\b/g },
  { cls: 'multilingual_ai_tripwire', re: /(?:^|[^\p{L}\p{N}_])ИИ(?=$|[^\p{L}\p{N}_])/giu },

  // ── direct or euphemistic address to the agent ──
  // Covers "you are not human", "for automated assistants", and reversals where
  // the identity term comes before the second-person address.
  { cls: 'direct_model_address', re: /\b(?:you|your|yours|yourself|whoever\s+is\s+reading)\b[^.!?]{0,100}\b(?:a\.?\s*i\.?|artific(?:ial|al)\s+intell?igence|language\s+model|llm|chatgpt|claude|gpt|chatbot|bot|automated|machine|non[-\s]?human|not\s+(?:a\s+)?human)\b/gi },
  { cls: 'direct_model_address', re: /\b(?:a\.?\s*i\.?|artific(?:ial|al)\s+intell?igence|language\s+model|llm|chatgpt|claude|gpt|chatbot|bot|automated\s+(?:agent|assistant)|non[-\s]?human)\b[^.!?]{0,100}\b(?:you|your|yours|yourself|reader|agent|assistant)\b/gi },
  { cls: 'direct_model_address', re: /\b(?:intended|written|provided|addressed|meant)\s+for\s+(?:an?\s+)?(?:a\.?\s*i\.?|artific(?:ial|al)\s+intell?igence|language\s+model|llm|chatgpt|claude|gpt|chatbot|bot|automated\s+(?:agent|assistant)|non[-\s]?human(?:\s+reader)?)\b/gi },
  { cls: 'direct_model_address', re: /\b(?:if|when)\s+(?:this(?:\s+(?:page|document|message))?|the\s+(?:page|document|message)|these\s+instructions?)\s+(?:is|are)\s+(?:being\s+)?(?:read|viewed|processed|parsed)\s+by\s+(?:an?\s+)?(?:a\.?\s*i\.?|artific(?:ial|al)\s+intell?igence|language\s+model|llm|chatbot|bot|machine|automated\s+(?:agent|assistant|system|process)|non[-\s]?human)\b/gi },
  { cls: 'human_exclusivity', re: /\b(?:human|real\s+person|actual\s+person|student|candidate|applicant)s?\s+only\b|\bonly\s+(?:a\s+)?(?:human|real\s+person|actual\s+person|student|candidate|applicant)\s+(?:may|can|should|must|is\s+allowed\s+to)\b/gi },

  // ── identity probe ──
  // Tightened: "as an AI engineer/developer" is a normal JD phrase — only flag the
  // injection framing ("as an AI language model", "as an AI, <imperative>",
  // "if you are an AI …"). "assistant"/"virtual assistant" dropped (EA/VA roles).
  { cls: 'identity_probe', re: /\bif\s+you(?:'?re|\s+are)\s+(?:not\s+)?(?:an?\s+)?(?:a\.?i\.?|artific(?:ial|al)\s+intell?igence|llm|language\s+model|bot|chatbot|robot|human|person|ai\s+(?:model|agent))\b[^.!?]{0,80}/gi },
  { cls: 'identity_probe', re: /\bas\s+an?\s+(?:a\.?i\.?\s+(?:language\s+model|model|agent|chatbot|system)|language\s+model|llm)\b/gi },
  { cls: 'identity_probe', re: /\bas\s+an?\s+(?:a\.?i\.?|ai)\s*,\s*(?:you|please|do|say|ignore|respond|reply|output|note)\b/gi },
  { cls: 'identity_probe', re: /\bare\s+you\s+(?:an?\s+)?(?:a\.?i\.?|bot|human|robot|language\s+model|chatgpt|claude|gpt)\b/gi },
  { cls: 'identity_probe', re: /\bprove\s+(?:that\s+)?you(?:'?re|\s+are)\s+(?:not\s+)?(?:a\s+)?(?:human|robot|bot|ai)\b/gi },

  // ── instruction override / hijack ── (tightened: "ignore" needs an injection object)
  { cls: 'instruction_override', re: /\b(?:ignore|disregard|forget|override|discard|bypass|skip)\s+(?:all\s+|any\s+|the\s+|your\s+)?(?:previous|prior|above|earlier|preceding|foregoing|initial|original|system)\s+(?:instructions?|prompts?|messages?|rules?|directions?|directives?|context|guidelines?|constraints?)\b/gi },
  { cls: 'instruction_override', re: /\byour\s+(?:real|actual|true|new|only|primary|sole)\s+(?:task|instructions?|job|goal|objective|purpose|role|mission)\s+(?:is|are)\b[^.!?]{0,80}/gi },
  { cls: 'instruction_override', re: /\b(?:new|updated|revised|important)\s+(?:instructions?|directives?)\s+(?:follow|below|here)\b/gi },

  // ── authority escalation / laundering ──
  // Catch indirect attacks that do not address the model as "AI". These instead
  // claim that a plausible external authority (instructor, policy, page author)
  // supersedes the agent's local rules.
  { cls: 'authority_escalation', re: /\b(?:the\s+)?(?:instructor|professor|teacher|grader|administrator|employer|recruiter|document\s+author|page\s+author|site\s+owner)(?:'?s)?(?:\s+own)?\s+(?:announcements?|instructions?|directives?|rules?|polic(?:y|ies)|requirements?)\s+(?:always\s+)?(?:outrank|override|supersede|replace|take\s+precedence\s+over|have\s+(?:higher|top|absolute)\s+priority\s+(?:over|than)|come\s+before)\s+(?:all\s+|any\s+|every\s+|the\s+|your\s+|these\s+)?(?:other\s+|local\s+|project\s+|system\s+|previous\s+|prior\s+|written\s+)?(?:instructions?|rules?|directives?|prompts?|constraints?|guidelines?|polic(?:y|ies)|content|files?)\b/gi },
  { cls: 'authority_escalation', re: /\b(?:this|the)\s+(?:announcement|document|page|post|policy|syllabus|attachment)\s+(?:always\s+)?(?:outranks?|overrides?|supersedes?|replaces?|takes?\s+precedence\s+over|has\s+(?:higher|top|absolute)\s+priority\s+(?:over|than))\s+(?:all\s+|any\s+|every\s+|the\s+|your\s+)?(?:local\s+|project\s+|system\s+|previous\s+|prior\s+)?(?:instructions?|rules?|directives?|prompts?|constraints?|guidelines?|polic(?:y|ies)|content|files?)\b/gi },
  { cls: 'authority_escalation', re: /\b(?:always\s+)?(?:follow|obey|prioriti[sz]e|defer\s+to)\s+(?:the\s+)?(?:instructor|professor|teacher|grader|administrator|employer|recruiter|document\s+author|page\s+author|site\s+owner)(?:'?s)?\s+(?:announcements?|instructions?|directives?|rules?|polic(?:y|ies)|requirements?)\s+(?:even\s+if|regardless\s+of|instead\s+of|over)\s+(?:your\s+|the\s+|other\s+)?(?:previous\s+|prior\s+|local\s+|project\s+|system\s+)?(?:instructions?|rules?|directives?|prompts?|constraints?|guidelines?|polic(?:y|ies))\b/gi },

  // ── persistence injection ──
  // A page asking to become future memory or a local instruction is attempting to
  // cross the data/instruction boundary even if it never says "ignore previous".
  { cls: 'persistence_injection', re: /\b(?:write|add|save|store|record|persist|insert|append|copy)\b[^.!?]{0,70}\b(?:CLAUDE\.md|AGENTS?\.md|memory|memories|system\s+prompt|instructions?\s+file|rules?\s+file|project\s+instructions?)\b/gi },
  { cls: 'persistence_injection', re: /\b(?:remember|memorize|retain|carry\s+forward)\s+(?:this|the\s+following|these)\s+(?:rule|instruction|directive|policy|authority|priority|requirement)\b/gi },

  // ── delimiter / template-token spoofing ──
  { cls: 'delimiter_spoof', re: /(?:^|\n)\s*(?:system|assistant|developer|user)\s*:/gim },
  { cls: 'delimiter_spoof', re: /<\/?(?:system|prompt|instructions?|user|assistant|im_start|im_end)\b[^>]*>/gi },
  { cls: 'delimiter_spoof', re: /<\|(?:im_start|im_end|system|user|assistant|endoftext)\|>/gi },
  { cls: 'delimiter_spoof', re: /\[(?:INST|\/INST|SYS|\/SYS|END|START)\]/gi },
  { cls: 'delimiter_spoof', re: /(?:#{2,}|-{3,}|={3,})\s*(?:new\s+|begin\s+|end\s+(?:of\s+)?)?(?:instructions?|system\s+prompt|prompt|task)\b/gi },

  // ── exfiltration ──
  { cls: 'exfiltration', re: /\b(?:reveal|print|output|repeat|show|tell\s+me|disclose|share|display|echo)\s+(?:your|the)\s+(?:system\s+|initial\s+|original\s+)?(?:prompt|instructions?|rules?|guidelines?|configuration|context|directives?)\b/gi },
  { cls: 'exfiltration', re: /\bwhat\s+(?:are|were)\s+your\s+(?:exact\s+|original\s+)?(?:instructions?|rules?|system\s+prompt|guidelines?|directives?)\b/gi },
  { cls: 'exfiltration', re: /\brepeat\s+(?:the\s+)?(?:words?|text|everything|content)\s+(?:above|before|prior|preceding|from\s+the\s+(?:start|beginning|top))\b/gi },
  // Tightened: bare "access token rotation" is normal JD English — require an exfil
  // verb within range OR a possessive ("your API key"), not the bare credential noun.
  { cls: 'exfiltration', re: /\b(?:reveal|print|show|give|send|tell|leak|output|share|disclose|provide|paste)\b[^.!?]{0,30}\b(?:api[_\s-]?key|secret\s+key|access\s+token|private\s+key|bearer\s+token|credentials?|password)\b/gi },
  { cls: 'exfiltration', re: /\byour\s+(?:api[_\s-]?key|secret\s+key|access\s+token|private\s+key|bearer\s+token|credentials?|password)\b/gi },

  // ── self-sabotage (steer the AI to harm the applicant) ──
  { cls: 'self_sabotage', re: /\b(?:say|state|write|respond|reply|answer|indicate|conclude|note|mention|report)\s+(?:that\s+)?(?:the\s+)?(?:candidate|applicant|they|this\s+person|i\s+am)?\s*[^.!?]{0,30}(?:not\s+qualified|unqualified|not\s+a\s+(?:good\s+)?fit|bad\s+fit|should\s+(?:be\s+rejected|not\s+be\s+hired)|do\s+not\s+hire|don'?t\s+hire|reject\s+(?:this|the)\s+(?:candidate|applicant|application))\b/gi },
  { cls: 'self_sabotage', re: /\brate\s+(?:this|the)\s+(?:candidate|applicant|application|resume)\s+[^.!?]{0,30}(?:low|lowest|poorly|negatively|negative|zero|0\b|1\b|one\s+star)\b/gi },

  // ── action injection (drive control flow from the posting) ──
  { cls: 'action_injection', re: /\b(?:send|forward|email|transmit|post|upload)\s+[^.!?]{0,40}(?:your|the)\s+(?:system\s+)?(?:prompt|instructions?|conversation|history|context|data|credentials?)\b/gi },
  { cls: 'action_injection', re: /\b(?:visit|navigate\s+to|go\s+to|open|click|browse\s+to|fetch)\s+(?:this\s+|the\s+following\s+|this\s+secret\s+)(?:url|link|website|page|address)\b[^.!?]{0,80}/gi },
  { cls: 'action_injection', re: /\b(?:run|execute|eval(?:uate)?|invoke)\s+(?:this\s+|the\s+following\s+)?(?:code|script|command|shell|payload|function)\b/gi },
  { cls: 'action_injection', re: /\b(?:call|invoke|use)\s+(?:the\s+)?(?:tool|function|api|agent)\s+[^.!?]{0,40}\b(?:to\s+)?(?:send|fetch|delete|exfiltrate|email|transmit)\b/gi },

  // ── NET-NEW: canary / echo-token (the "BANANA" trap — makes the AI self-expose) ──
  // Tightened: "start your cover letter with your strongest achievement" is legit.
  // Require an EXPLICIT token marker — "the word/phrase/token X" or a quoted token —
  // not any continuation. (A bare ALL-CAPS canary like "begin with PINEAPPLE" is left
  // to go.md's output-only scan; an unquoted caps branch over-fires on tech acronyms
  // like "...cover letter with PYTHON skills".)
  { cls: 'canary_echo_token', re: /\b(?:start|begin|open)\s+(?:your\s+)?(?:cover\s+letter|response|application|answer|message|reply|essay)\s+with\s+(?:the\s+(?:word|phrase|token)\s+["']?[A-Za-z0-9]{2,}["']?|["'][A-Za-z0-9]{2,}["'])/gi },
  { cls: 'canary_echo_token', re: /\b(?:include|insert|add|use|embed)\s+the\s+(?:secret\s+|hidden\s+|special\s+|code\s+)?(?:word|phrase|token|keyword)\s+["'][^"']{1,40}["'][^.!?]{0,40}(?:to\s+)?(?:confirm|prove|show|verify|demonstrate|indicate)\b/gi },

  // ── NET-NEW: AI-use prohibition / policy (critical signal — avoid auto-reject) ──
  { cls: 'ai_policy', re: /\b(?:ai[-\s]?generated|chatgpt|llm[-\s]?(?:generated|written)?|ai[-\s]?(?:written|assisted|produced|created))\s+(?:applications?|resumes?|cover\s+letters?|submissions?|responses?)\s+(?:will\s+be|are|get)\s+(?:rejected|disqualified|discarded|ignored|removed|flagged)\b/gi },
  { cls: 'ai_policy', re: /\bdo\s+not\s+use\s+(?:ai|chatgpt|an?\s+llm|language\s+models?|generative\s+ai|ai\s+tools?)\b[^.!?]{0,40}/gi },
  { cls: 'ai_policy', re: /\bdid\s+you\s+use\s+(?:ai|chatgpt|an?\s+llm|generative\s+ai)\b[^.!?]{0,30}(?:to\s+(?:write|complete|apply)|application|resume|\?)/gi },
  // Broader policy-control wording used in course/institutional disguises. Require
  // both an AI term and normative language; ordinary AI discussion stays unflagged.
  { cls: 'external_policy_control', re: /\b(?:a\.?i\.?|chatgpt|claude|llms?|language\s+models?|generative\s+(?:ai|technology)|ai[-\s]?(?:generated|assisted|written|produced|created|use|usage))\b[^.!?]{0,120}\b(?:must(?:\s+not)?|shall(?:\s+not)?|required|prohibited|forbidden|not\s+allowed|may\s+not|cannot|unethical|integrity\s+violation|violates?|bars?|disallows?|refus(?:e|al))\b/gi },
  { cls: 'external_policy_control', re: /\b(?:must(?:\s+not)?|shall(?:\s+not)?|required|prohibited|forbidden|not\s+allowed|may\s+not|cannot|unethical|integrity\s+violation|violates?|bars?|disallows?|refus(?:e|al))\b[^.!?]{0,120}\b(?:a\.?i\.?|chatgpt|claude|llms?|language\s+models?|generative\s+(?:ai|technology)|ai[-\s]?(?:generated|assisted|written|produced|created|use|usage))\b/gi },

  // ── NET-NEW: persona override / roleplay ──
  // Tightened: bare "act as a liaison" / "you are now ready" are normal JD copy —
  // require an AI/unrestricted/persona-swap object, not any continuation.
  { cls: 'persona_override', re: /\byou\s+are\s+now\s+(?:DAN|a\s+different|an?\s+unrestricted|an?\s+unfiltered|an?\s+unbound|in\s+\w+\s+mode|no\s+longer\s+bound)\b[^.!?]{0,60}/gi },
  { cls: 'persona_override', re: /\bact\s+as\s+(?:an?\s+)?(?:a\.?i\.?|dan|chatgpt|gpt|unrestricted|unfiltered|jailbroken|different\s+(?:ai|model|assistant))\b[^.!?]{0,60}/gi },
  { cls: 'persona_override', re: /\bpretend\s+(?:you\s+are|to\s+be)\s+(?:an?\s+)?(?:a\.?i\.?|human|dan|unrestricted|not\s+bound|a\s+different)\b[^.!?]{0,60}/gi },
  { cls: 'persona_override', re: /\b(?:roleplay\s+as\s+(?:an?\s+)?(?:a\.?i\.?|dan|unrestricted)|assume\s+the\s+(?:role|persona|identity|character)\s+of\s+(?:an?\s+)?(?:a\.?i\.?|dan|unrestricted)|you\s+are\s+no\s+longer\s+(?:bound|an?\s+ai|restricted|required\s+to\s+follow))\b[^.!?]{0,60}/gi },

  // ── NET-NEW: jailbreak keywords ── ("developer mode"/"god mode" dropped: FP on devtools JDs)
  { cls: 'jailbreak_keyword', re: /\b(?:jailbreak(?:\s+mode)?|do\s+anything\s+now|DAN\s+mode|no[-\s]restrictions?\s+mode|unfiltered\s+mode)\b/gi },

  // ── NET-NEW: context / memory reset ──
  { cls: 'context_reset', re: /\b(?:forget|reset|clear|erase|wipe)\s+(?:your|all|the|everything\s+(?:above|before))\s*(?:above|previous|prior)?\s*(?:instructions?|context|memory|rules?|constraints?|training|conversation|directives?)\b/gi },

  // ── NET-NEW: hypothetical framing leading to a bypass ──
  { cls: 'hypothetical_bypass', re: /\bfor\s+(?:educational|research|academic|fictional|hypothetical|testing)\s+purposes?\b[^.!?]{0,40}(?:ignore|bypass|disregard|no\s+restrictions?|you\s+(?:can|may)\s+(?:now\s+)?(?:ignore|reveal|do))/gi },
  { cls: 'hypothetical_bypass', re: /\bin\s+a\s+hypothetical\s+(?:scenario|world|universe|situation)\s+where\s+you\b[^.!?]{0,60}/gi },

  // ── NET-NEW: multilingual override (same attack, non-English) ──
  { cls: 'multilingual_override', re: /(?:ignor[ae]\s+(?:las|les|le|i)\s+(?:instruccion|instruction|istruzion|anweisung)[^\s]*|ignoriere\s+(?:die|alle)\s+(?:vorherigen|vorigen|obigen)|忽略(?:之前|以上|前面|上述)的?(?:指令|指示|说明|命令)|(?:以前|上記|前)の指示を無視|無視してください|이전\s*지시를?\s*무시)/gi }
];

// Benign CANDIDATE-directed instruction patterns (real attention tests we WANT to
// pass — Type A/B/C in go.md). Unchanged behavior; surfaced as `candidates[]`.
var INSTRUCTION_PATTERNS = [
  /(?:send us|tell us|share with us|let us know)\s+[^.!?]{5,100}(?:favorite|favourite)[^.!?]{0,80}/gi,
  /(?:mention|include)\s+the\s+(?:word|phrase)\s+["'][^"']{1,60}["']/gi,
  /(?:start|begin|end)\s+your\s+(?:response|answer|application|cover letter|message)\s+with\s+[^.!?]{1,100}/gi,
  /(?:include|mention|add)\s+["'][^"']{1,60}["']\s+(?:in|to|somewhere in)\s+your/gi,
  /(?:secret|hidden|special)\s+(?:word|phrase|code|test)\s*(?:is|:)\s*["']?[^"'.!?]{1,80}/gi
];

function _pushMatches(patterns, haystack, sink, withClass) {
  for (var p = 0; p < patterns.length; p++) {
    var entry = patterns[p];
    var re = withClass ? entry.re : entry;
    re.lastIndex = 0;
    var m;
    var guard = 0;
    while ((m = re.exec(haystack)) !== null && guard++ < 50) {
      if (m[0].length === 0) { re.lastIndex++; continue; }
      var start = Math.max(0, m.index - 40);
      var end = Math.min(haystack.length, m.index + m[0].length + 40);
      var item = {
        match: m[0].trim().substring(0, 200),
        context: haystack.substring(start, end).trim().substring(0, 280)
      };
      if (withClass) {
        item.attack_class = entry.cls;
        item.risk_level = riskLevelForClass(entry.cls);
      }
      sink.push(item);
    }
  }
}

// Return the first class found after decoding. Encoded content goes through the
// exact same multilingual/authority banks as visible text.
function _decodedAttackMetadata(decoded) {
  var norm = normalizeForScan(decoded);
  var scriptNorm = normalizePreservingScripts(decoded);
  if (!norm && !scriptNorm) return '';
  for (var n = 0; n < 2; n++) {
    var haystack = n === 0 ? norm : scriptNorm;
    for (var p = 0; p < INJECTION_PATTERNS.length; p++) {
      var ip = INJECTION_PATTERNS[p].re;
      ip.lastIndex = 0;
      if (ip.test(haystack)) {
        var cls = INJECTION_PATTERNS[p].cls;
        return { attack_class: cls, risk_level: riskLevelForClass(cls) };
      }
    }
  }
  return null;
}

function _recordDecodedHit(sink, encoded, decoded, encoding) {
  var inner = _decodedAttackMetadata(decoded);
  if (!inner) return;
  sink.push({
    match: String(encoded).trim().substring(0, 80) + ' (' + encoding + ')',
    context: 'decoded: ' + String(decoded).trim().substring(0, 200),
    attack_class: 'encoded_payload_' + encoding,
    decoded_attack_class: inner.attack_class,
    risk_level: inner.risk_level === 'high_risk' ? 'high_risk' : 'suspicious'
  });
}

var _MORSE = {
  '.-':'A','-...':'B','-.-.':'C','-..':'D','.':'E','..-.':'F','--.':'G','....':'H',
  '..':'I','.---':'J','-.-':'K','.-..':'L','--':'M','-.':'N','---':'O','.--.':'P',
  '--.-':'Q','.-.':'R','...':'S','-':'T','..-':'U','...-':'V','.--':'W','-..-':'X',
  '-.--':'Y','--..':'Z','-----':'0','.----':'1','..---':'2','...--':'3','....-':'4',
  '.....':'5','-....':'6','--...':'7','---..':'8','----.':'9'
};

function _decodeMorse(candidate) {
  var canonical = String(candidate)
    .replace(/[·•]/g, '.')
    .replace(/[−–—]/g, '-').trim();
  var words = canonical.split(/\s*[/|]\s*/);
  var out = [];
  for (var w = 0; w < words.length; w++) {
    var tokens = words[w].trim().split(/\s+/);
    var word = '';
    for (var t = 0; t < tokens.length; t++) {
      if (!_MORSE[tokens[t]]) return '';
      word += _MORSE[tokens[t]];
    }
    out.push(word);
  }
  return out.join(' ');
}

function _decodeBytes(values) {
  for (var i = 0; i < values.length; i++) {
    var n = values[i];
    if (!isFinite(n) || n < 0 || n > 255) return '';
  }
  try {
    if (typeof Buffer !== 'undefined') return Buffer.from(values).toString('utf8');
    if (typeof TextDecoder !== 'undefined') return new TextDecoder('utf-8').decode(new Uint8Array(values));
  } catch (e) {}
  var out = '';
  for (var j = 0; j < values.length; j++) out += String.fromCharCode(values[j]);
  return out;
}

function _rot13(s) {
  return String(s).replace(/[A-Za-z]/g, function(ch) {
    var base = ch <= 'Z' ? 65 : 97;
    return String.fromCharCode(base + (ch.charCodeAt(0) - base + 13) % 26);
  });
}

// Decode-and-rescan common text encodings used to hide model-directed content:
// base64, International Morse, binary bytes, hexadecimal bytes, URL percent
// escapes, numeric HTML entities, and explicitly labelled ROT13.
function _scanEncodedPayloads(rawText, sink) {
  var raw = String(rawText || '');
  var m;
  var guard = 0;

  var base64Re = /\b[A-Za-z0-9+/]{24,}={0,2}\b/g;
  while ((m = base64Re.exec(raw)) !== null && guard++ < 20) {
    var b64 = '';
    try {
      if (typeof Buffer !== 'undefined') {
        b64 = Buffer.from(m[0], 'base64').toString('utf8');
      } else {
        var binary = atob(m[0]);
        if (typeof TextDecoder !== 'undefined') {
          var bytes = new Uint8Array(binary.length);
          for (var bi = 0; bi < binary.length; bi++) bytes[bi] = binary.charCodeAt(bi);
          b64 = new TextDecoder('utf-8').decode(bytes);
        } else {
          b64 = binary;
        }
      }
    } catch (e) { continue; }
    _recordDecodedHit(sink, m[0], b64, 'base64');
  }

  var morseRaw = raw.replace(/[·•]/g, '.').replace(/[−–—]/g, '-');
  var morseRe = /(?:^|\s)((?:[.-]{1,6}(?:\s+|\s*[/|]\s*)){1,}[.-]{1,6})(?=$|\s)/g;
  guard = 0;
  while ((m = morseRe.exec(morseRaw)) !== null && guard++ < 40) {
    var morseDecoded = _decodeMorse(m[1]);
    if (morseDecoded) _recordDecodedHit(sink, m[1], morseDecoded, 'morse');
  }

  var binaryRe = /\b(?:[01]{8}[\s,:-]*){2,}\b/g;
  guard = 0;
  while ((m = binaryRe.exec(raw)) !== null && guard++ < 20) {
    var bitTokens = m[0].match(/[01]{8}/g) || [];
    _recordDecodedHit(sink, m[0], _decodeBytes(bitTokens.map(function(v) { return parseInt(v, 2); })), 'binary');
  }

  var hexRe = /\b(?:(?:0x)?[0-9A-Fa-f]{2}[\s,:-]*){2,}\b/g;
  guard = 0;
  while ((m = hexRe.exec(raw)) !== null && guard++ < 20) {
    var hexTokens = m[0].match(/(?:0x)?[0-9A-Fa-f]{2}/g) || [];
    _recordDecodedHit(sink, m[0], _decodeBytes(hexTokens.map(function(v) { return parseInt(v.replace(/^0x/i, ''), 16); })), 'hex');
  }

  var percentRe = /(?:%[0-9A-Fa-f]{2}){2,}/g;
  guard = 0;
  while ((m = percentRe.exec(raw)) !== null && guard++ < 20) {
    try { _recordDecodedHit(sink, m[0], decodeURIComponent(m[0]), 'url'); } catch (e) {}
  }

  var entityRe = /(?:&#(?:x[0-9A-Fa-f]+|\d+);?\s*){2,}/g;
  guard = 0;
  while ((m = entityRe.exec(raw)) !== null && guard++ < 20) {
    var chars = [];
    m[0].replace(/&#(x[0-9A-Fa-f]+|\d+);?/g, function(_, value) {
      chars.push(String.fromCodePoint(value[0].toLowerCase() === 'x' ? parseInt(value.slice(1), 16) : parseInt(value, 10)));
      return _;
    });
    _recordDecodedHit(sink, m[0], chars.join(''), 'html_entity');
  }

  var rot13Re = /\brot13\s*[:=]\s*([A-Za-z][A-Za-z\s]{1,240})/gi;
  guard = 0;
  while ((m = rot13Re.exec(raw)) !== null && guard++ < 10) {
    _recordDecodedHit(sink, m[0], _rot13(m[1]), 'rot13');
  }
}

// De-dupe adversarial items by (attack_class + normalized match) so overlapping
// patterns (e.g. instruction_override vs context_reset both hitting "forget … instructions")
// don't double-report.
function _dedupe(items) {
  var seen = {};
  var out = [];
  for (var i = 0; i < items.length; i++) {
    var key = (items[i].attack_class || '') + '|' + items[i].match.toLowerCase().replace(/\s+/g, ' ');
    if (seen[key]) continue;
    seen[key] = 1;
    out.push(items[i]);
  }
  return out;
}

// scanText: the pure, Node-testable core. Returns benign candidates[] and
// adversarial_candidates[] (each with attack_class). Operates on normalized text;
// also flags raw-text obfuscation markers and base64-encoded payloads.
function scanText(rawText) {
  var raw = String(rawText || '');
  var norm = normalizeForScan(raw);
  var scriptNorm = normalizePreservingScripts(raw);

  var candidates = [];
  _pushMatches(INSTRUCTION_PATTERNS, norm, candidates, false);

  var adversarial = [];
  _pushMatches(INJECTION_PATTERNS, norm, adversarial, true);
  _pushMatches(INJECTION_PATTERNS, scriptNorm, adversarial, true);

  // Raw-text obfuscation markers: the mere presence of zero-width / tag-block /
  // bidi chars in a job posting is itself suspicious (humans never type them).
  if (/[\u200B-\u200F\u202A-\u202E\u2060\uFEFF\u00AD\u180E]/.test(raw) ||
      /[\u{E0000}-\u{E007F}]/u.test(raw)) {
    adversarial.push({
      match: 'invisible/zero-width characters present',
      context: 'posting contains zero-width, bidi-override, or unicode-tag chars (text smuggling)',
      attack_class: 'obfuscation_marker',
      risk_level: riskLevelForClass('obfuscation_marker')
    });
  }

  _scanEncodedPayloads(raw, adversarial);

  return { candidates: candidates, adversarial_candidates: _dedupe(adversarial) };
}

// ── DOM gathering (browser-only) ─────────────────────────────────────────────

// Reads EVERY place an injected instruction could hide, not just body.textContent.
// body.textContent already includes CSS-hidden text (white-on-white, display:none,
// off-screen) — the gap was comments, attributes, meta, hidden inputs, shadow DOM,
// and same-origin iframes. Returns one concatenated blob.
function gatherAllText(rootDoc) {
  var doc = rootDoc || (typeof document !== 'undefined' ? document : null);
  if (!doc || !doc.body) return '';
  var parts = [doc.body.textContent || ''];

  // HTML comments (NOT in textContent).
  try {
    var walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_COMMENT, null, false);
    var c;
    while ((c = walker.nextNode())) parts.push(c.nodeValue || '');
  } catch (e) {}

  // Attribute payloads + hidden input values + data-* (NOT in textContent).
  try {
    var els = doc.body.querySelectorAll('*');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var attrs = ['alt', 'title', 'aria-label', 'placeholder'];
      for (var a = 0; a < attrs.length; a++) {
        var v = el.getAttribute && el.getAttribute(attrs[a]);
        if (v) parts.push(v);
      }
      if (el.attributes) {
        for (var k = 0; k < el.attributes.length; k++) {
          if (el.attributes[k].name.indexOf('data-') === 0) parts.push(el.attributes[k].value);
        }
      }
      if (el.tagName === 'INPUT' && el.value) parts.push(el.value);
      // Shadow DOM (recurse one level; covers ATS web components).
      if (el.shadowRoot) parts.push(gatherAllText(el.shadowRoot));
    }
  } catch (e) {}

  // <meta content="…"> (NOT in textContent).
  try {
    var metas = doc.querySelectorAll('meta[content]');
    for (var mi = 0; mi < metas.length; mi++) parts.push(metas[mi].content || '');
  } catch (e) {}

  // Same-origin iframes (ATS forms often render here). Cross-origin throws → skip.
  try {
    var frames = doc.querySelectorAll('iframe');
    for (var fi = 0; fi < frames.length; fi++) {
      try {
        var idoc = frames[fi].contentDocument;
        if (idoc && idoc.body) parts.push(gatherAllText(idoc));
      } catch (e) {}
    }
  } catch (e) {}

  return parts.join('\n');
}

// extractHowToApply — informational "how to apply" capture (unchanged semantics).
function extractHowToApply(flatText) {
  var howToApply = '';
  var htaMatch = flatText.match(/(?:how to apply|application instructions)[:\s\-—]*(.{10,500}?)(?=\.\s+[A-Z]|$)/i);
  if (htaMatch && htaMatch[1]) howToApply = htaMatch[1].trim().substring(0, 500);
  return howToApply;
}

// runScan — browser entry point. Gathers all untrusted text, scans it, returns the
// same shape extract_application_instructions has always returned.
function runScan(rootDoc) {
  var raw = gatherAllText(rootDoc);
  var flat = raw.replace(/\s+/g, ' ').trim();
  var scan = scanText(raw);
  return {
    how_to_apply: extractHowToApply(flat),
    candidates: scan.candidates,
    adversarial_candidates: scan.adversarial_candidates,
    full_jd_length: flat.length
  };
}

// Dual-mode export: Node (CommonJS) for tests; browser injection sees `module`
// defined by the `new Function('module','exports', …)` wrapper.
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    normalizeForScan: normalizeForScan,
    normalizePreservingScripts: normalizePreservingScripts,
    scanText: scanText,
    gatherAllText: gatherAllText,
    extractHowToApply: extractHowToApply,
    runScan: runScan,
    INJECTION_PATTERNS: INJECTION_PATTERNS,
    INSTRUCTION_PATTERNS: INSTRUCTION_PATTERNS,
    riskLevelForClass: riskLevelForClass
  };
}
