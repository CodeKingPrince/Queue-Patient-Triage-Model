"""Limited spoken-input normalization for the existing English triage rules."""
import re
import unicodedata

Language = str
LANGUAGES = ("auto", "hi", "en", "hinglish")
DEVANAGARI = re.compile(r"[\u0900-\u097f]")
DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
SYMPTOMS = {
    "chest pain": ("सीने में दर्द", "सीने में दरद", "छाती में दर्द", "seene mein dard", "seene me dard", "sine mein dard", "chhati mein dard"),
    "difficulty breathing": ("सांस लेने में दिक्कत", "सांस लेने में तकलीफ", "सांस नहीं आ रही", "सांस नहीं ले पा", "सांस फूल रही", "दम घुट", "saans nahi aa rahi", "saans phool rahi", "saans lene mein dikkat", "saans lene me takleef", "saans lene mein takleef"),
    "severe bleeding": ("बहुत खून बह रहा", "ज्यादा खून बह", "bahut khoon beh", "bahut bleeding"),
    "loss of consciousness": ("होश नहीं", "बेहोशी", "बेहोश", "behosh", "hosh nahi"),
    "seizure": ("दौरा", "दौरे", "daura", "fits"),
    "major injury": ("गंभीर चोट", "बड़ी चोट", "gambhir chot", "badi chot"),
    "high fever": ("तेज बुखार", "tez bukhar", "bahut bukhar"),
    "fever": ("बुखार", "bukhar", "bukhaar"),
    "stomach pain": ("पेट में दर्द", "पेट दर्द", "pet mein dard", "pet me dard", "pet dard"),
    "headache": ("सिर में दर्द", "सर में दर्द", "सिर दर्द", "sir mein dard", "sar me dard", "sar dard"),
    "back pain": ("पीठ में दर्द", "पीठ दर्द", "peeth mein dard", "kamar dard"),
    "ear pain": ("कान में दर्द", "kaan mein dard"),
    "sore throat": ("गले में दर्द", "gale mein dard"),
    "vomiting": ("उल्टी", "ulti", "vomit"),
    "diarrhea": ("दस्त", "loose motion"),
    "cough": ("खांसी", "khansi", "khaansi"),
    "body pain": ("बदन दर्द", "बदन में दर्द", "badan dard", "badan mein dard", "badan me dard"),
    "pain": ("दर्द", "dard"),
}
LOCATIONS = {
    "पेट": "stomach", "पेट में": "stomach", "pet": "stomach", "pet mein": "stomach", "pet me": "stomach",
    "सीना": "chest", "सीने में": "chest", "छाती": "chest", "seena": "chest", "seene mein": "chest",
    "सर": "head", "सिर": "head", "sir": "head", "sar": "head",
    "पीठ": "back", "peeth": "back", "कमर": "back", "kamar": "back",
}
SEVERITY = {
    "mild": "MILD", "halka": "MILD", "halki": "MILD", "हल्का": "MILD", "हल्की": "MILD", "थोड़ा": "MILD",
    "moderate": "MODERATE", "medium": "MODERATE", "madhyam": "MODERATE", "मध्यम": "MODERATE",
    "severe": "SEVERE", "tez": "SEVERE", "तेज": "SEVERE", "बहुत तेज": "SEVERE", "bahut tez": "SEVERE",
    "1": "MILD", "2": "MODERATE", "3": "SEVERE",
}
HINDI_NUMBERS = (
    "शून्य एक दो तीन चार पांच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस बीस "
    "इक्कीस बाईस तेईस चौबीस पच्चीस छब्बीस सत्ताईस अट्ठाईस उनतीस तीस इकतीस बत्तीस तैंतीस चौंतीस पैंतीस छत्तीस सैंतीस अड़तीस उनतालीस चालीस "
    "इकतालीस बयालीस तैंतालीस चवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास पचास इक्यावन बावन तिरपन चौवन पचपन छप्पन सत्तावन अट्ठावन उनसठ साठ "
    "इकसठ बासठ तिरसठ चौंसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर सत्तर इकहत्तर बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उनासी अस्सी "
    "इक्यासी बयासी तिरासी चौरासी पचासी छियासी सत्तासी अट्ठासी नवासी नब्बे इक्यानवे बानवे तिरानवे चौरानवे पचानवे छियानवे सत्तानवे अट्ठानवे निन्यानवे सौ"
).split()
EN_SMALL = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
EN_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
ROMAN = {
    "shunya": 0, "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5,
    "chhe": 6, "che": 6, "chhah": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "bees": 20,
    "pachees": 25, "pachis": 25, "tees": 30, "paintis": 35, "paintees": 35, "chaalis": 40,
    "pachas": 50, "saath": 60, "sattar": 70, "assi": 80, "nabbe": 90, "sau": 100,
}
AFFIRMATIVE = {
    "yes", "yes correct", "yes that is correct", "yes that's correct", "correct", "that is correct", "haan",
    "ha", "han", "haan sahi hai", "bilkul sahi", "ji haan", "ji han", "हां", "जी हां", "हां सही है",
    "सही है", "बिल्कुल सही", "हां जी", "जी सही है", "yes sahi hai", "haan correct", "haan bilkul",
}
ROMAN_HINTS = re.compile(r"\b(mujhe|mere|mera|hai|hain|ho|raha|rahi|seene|saans|dard|bukhar|pet|din|umar|saal|chahiye)\b")
EN_HINTS = re.compile(r"\b(ticket|receipt|queue|pain|fever|doctor|wait|status|registration|check|mild|severe)\b")


def fold(text):
    text = unicodedata.normalize("NFKC", text).casefold().translate(DIGITS)
    return "".join(c for c in text.replace("ँ", "ं") if c not in "\u093c\u200c\u200d")


def words(text):
    return " ".join(re.findall(r"[a-z0-9']+|[\u0900-\u0963\u0970-\u097f]+", fold(text)))


NUMBER_WORDS = {words(word): i for i, word in enumerate(HINDI_NUMBERS)}
NUMBER_WORDS.update({word: i for i, word in enumerate(EN_SMALL)})
NUMBER_WORDS.update(ROMAN)
NUMBER_WORDS.update({"छः": 6, "छह": 6, "शुन्य": 0, "पंद्रा": 15, "पैतीस": 35})
PHRASES = {
    words(alias): canonical for canonical, aliases in SYMPTOMS.items() for alias in aliases
}
PHRASE_RE = re.compile(
    r"(?<!\S)(?:" + "|".join(re.escape(x) for x in sorted(PHRASES, key=len, reverse=True)) + r")(?!\S)"
)


def symptoms_for_rules(text):
    normalized = words(text)
    # Canonical English symptom phrases pass through the same existing rules.
    return PHRASE_RE.sub(lambda match: PHRASES[match[0]], normalized)


def follow_up_for_rules(text):
    normalized = words(text)
    return LOCATIONS.get(normalized, symptoms_for_rules(text))


def location(text):
    value = words(text)
    value = re.sub(r"^(?:(?:actually|sorry) )?(?:(?:in|on|around) )?(?:my |the )?", "", value)
    return LOCATIONS.get(value, value)


def affirmative(text):
    return words(text) in AFFIRMATIVE


def detect_language(text, current="hi"):
    value = words(text)
    if not value or affirmative(value) or number(value) is not None:
        return current
    if DEVANAGARI.search(value):
        return "hinglish" if EN_HINTS.search(value) else "hi"
    if ROMAN_HINTS.search(value):
        return "hinglish"
    if re.search(r"[a-z]", value):
        return "en"
    return current


def number(text):
    value = words(text)
    if value.isdigit():
        return int(value) if len(value) <= 4 else None
    if value in NUMBER_WORDS:
        return NUMBER_WORDS[value]
    hundred = re.fullmatch(r"(?:one hundred|एक सौ|ek sau)(?: (?:and )?(.+))?", value)
    if hundred:
        rest = number(hundred[1]) if hundred[1] else 0
        return 100 + rest if rest is not None and rest < 100 else None
    parts = value.split()
    if len(parts) in (1, 2) and parts[0] in EN_TENS:
        units = NUMBER_WORDS.get(parts[-1]) if len(parts) == 2 else 0
        if units is not None and 0 <= units < 10:
            return 20 + EN_TENS.index(parts[0]) * 10 + units
    return None


def age(text):
    normalized = words(text)
    normalized = re.sub(r"^(?:i am|i'm|meri umar(?: hai)?|मेरी उम्र|उम्र|मैं)\s+", "", normalized)
    normalized = re.sub(r"\s+(?:years?(?: old)?|साल|saal|वर्ष)(?: (?:hai|है|की हूं|का हूं))?$", "", normalized)
    result = number(normalized)
    return result if result is not None and 0 <= result <= 120 else None


def severity(text):
    value = words(text)
    return SEVERITY.get(value)


DURATION_CODES = ("LESS_THAN_24_HOURS", "1_TO_3_DAYS", "4_TO_7_DAYS", "MORE_THAN_1_WEEK")
DURATION_OPTIONS = dict(zip("1234", DURATION_CODES))


def duration(text):
    value = words(text)
    if value in DURATION_OPTIONS:
        return DURATION_OPTIONS[value]
    if value.replace(" ", "_").upper() in DURATION_CODES:
        return value.replace(" ", "_").upper()
    if value in {"today", "this morning", "this afternoon", "aaj", "aaj subah", "आज", "आज सुबह",
                 "आज से", "since today", "less than 24 hours", "चौबीस घंटे से कम"}:
        return DURATION_CODES[0]
    match = re.fullmatch(r"(?:for |since )?(.+?) (hours?|घंटे?|घंटों|ghante?|days?|दिन|दिनों|din|weeks?|हफ्ते?|हफ्तों|सप्ताह|haft[ae])(?: से| se)?", value)
    if match is None:
        return None
    quantity = number(match[1])
    if quantity is None or quantity <= 0:
        return None
    unit = match[2]
    if unit.startswith(("hour", "घंट", "ghant")):
        days = quantity / 24
    elif unit.startswith(("week", "हफ्त", "सप्ताह", "haft")):
        days = quantity * 7
    else:
        days = quantity
    return DURATION_CODES[0 if days < 1 else 1 if days <= 3 else 2 if days <= 7 else 3]


LETTERS = {"ए": "A", "बी": "B", "सी": "C", "डी": "D", "ई": "E", "एफ": "F",
           "ay": "A", "bee": "B", "see": "C", "dee": "D", "ee": "E", "eff": "F"}


def identifier(text):
    value = words(text).upper()
    prefix = re.match(r"^(O\s*P\s*D|ओ\s*पी\s*डी|DEMO\s*K\s*G\s*M\s*U|डेमो\s*के\s*जी\s*एम\s*यू)\s*", value)
    if not prefix:
        return None
    suffix = []
    for token in value[prefix.end():].split():
        symbol = LETTERS.get(token.lower())
        if symbol:
            suffix.append(symbol)
        elif re.fullmatch(r"[0-9A-F]+", token):
            suffix.append(token)
        else:
            digit = number(token)
            if digit is None or not 0 <= digit < 10:
                return None
            suffix.append(str(digit))
    result = "".join(suffix)
    is_receipt = value.startswith(("DEMO", "डेमो"))
    return ("DEMO-KGMU-" if is_receipt else "OPD-") + result if len(result) == (16 if is_receipt else 8) else None
