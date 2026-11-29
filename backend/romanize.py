"""Devanagari -> Roman Hindi/Urdu (Hinglish) transliteration.

Produces plain-ASCII Roman text the way Hindi/Urdu is written on social
media (e.g. "bhai na baatchit kaise hain aap"), not IAST/ISO diacritics
and not ITRANS capitals. Handles:
- long vowels aa/ee/oo, diphthongs ai/au
- nukta consonants for Urdu sounds (q, kh, gh, z, f)
- anusvara/chandrabindu as n
- schwa deletion: word-final inherent 'a' dropped, and a medial
  inherent 'a' dropped when the next syllable carries a vowel
  (e.g. "kartaa", "kamal", "baatcheet")
"""

VOWEL_SIGNS = {
    "\u093e": "aa",  # ा
    "\u093f": "i",   # ि
    "\u0940": "ee",  # ी
    "\u0941": "u",   # ु
    "\u0942": "oo",  # ू
    "\u0943": "ri",  # ृ
    "\u0947": "e",   # े
    "\u0948": "ai",  # ै
    "\u094b": "o",   # ो
    "\u094c": "au",  # ौ
    "\u0946": "e",   # ॆ short e
    "\u0949": "o",   # ॉ short o (stock, coffee)
    "\u094a": "o",   # ॊ short o
}

INDEP_VOWELS = {
    "\u0905": "a", "\u0906": "aa", "\u0907": "i", "\u0908": "ee",
    "\u0909": "u", "\u090a": "oo", "\u090b": "ri", "\u090f": "e",
    "\u0910": "ai", "\u0913": "o", "\u0914": "au",
    "\u090e": "e", "\u0911": "o",  # ऎ ऑ short e/o
}

# consonant -> roman (base form, before nukta handling)
CONSONANTS = {
    "\u0915": "k", "\u0916": "kh", "\u0917": "g", "\u0918": "gh",
    "\u0919": "ng", "\u091a": "ch", "\u091b": "chh", "\u091c": "j",
    "\u091d": "jh", "\u091e": "n", "\u091f": "t", "\u0920": "th",
    "\u0921": "d", "\u0922": "dh", "\u0923": "n", "\u0924": "t",
    "\u0925": "th", "\u0926": "d", "\u0927": "dh", "\u0928": "n",
    "\u092a": "p", "\u092b": "ph", "\u092c": "b", "\u092d": "bh",
    "\u092e": "m", "\u092f": "y", "\u0930": "r", "\u0932": "l",
    "\u0935": "v", "\u0936": "sh", "\u0937": "sh", "\u0938": "s",
    "\u0939": "h", "\u0958": "q", "\u0959": "kh", "\u095a": "gh",
    "\u095b": "z", "\u095c": "r", "\u095d": "rh", "\u095e": "f",
    "\u095f": "y",
}

# conjuncts written as a single codepoint cluster handled by the loop
CONJUNCTS = {
    "\u0915\u094d\u0937": "ksh",  # क्ष
    "\u0924\u094d\u0930": "tr",   # त्र
    "\u091c\u094d\u091e": "gy",   # ज्ञ
    "\u0936\u094d\u0930": "shr",  # श्र
}

VIRAMA = "\u094d"
NUKTA = "\u093c"
ANUSVARA = "\u0902"   # ं
CHANDRABINDU = "\u0901"  # ँ

# nukta consonant -> Urdu roman (applied when nukta follows)
NUKTA_MAP = {
    "\u0915": "q", "\u0916": "kh", "\u0917": "gh",
    "\u091c": "z", "\u092b": "f", "\u0921": "r",
}


def _is_consonant(ch: str) -> bool:
    return ch in CONSONANTS


def _romanize_word(word: str) -> str:
    """Romanize one Devanagari word."""
    # Non-Devanagari words (numbers, latin, punctuation) pass through.
    if not any("\u0900" <= c <= "\u097f" for c in word):
        return word
    out = []
    i = 0
    n = len(word)
    # index of the first consonant in the word (for the word-initial rule)
    first_cons_idx = None
    for j, c in enumerate(word):
        if _is_consonant(c):
            first_cons_idx = j
            break
    while i < n:
        c = word[i]
        # conjuncts
        matched = False
        for conj, rom in CONJUNCTS.items():
            if word.startswith(conj, i):
                out.append(rom)
                i += len(conj)
                matched = True
                break
        if matched:
            continue
        if c in INDEP_VOWELS:
            rom = INDEP_VOWELS[c]
            # vowel glide: an independent short/diphthong vowel after
            # another vowel takes a y/w glide (oye, aaye). Long ee/oo
            # contract instead (bhai, koi) via the replacements below.
            if out and rom in ("e", "ai", "o", "au"):
                last = out[-1][-1] if out[-1] else ""
                if last in "aeiou":
                    if rom.startswith(("e", "ai")):
                        rom = "y" + rom
                    elif rom.startswith(("o", "au")):
                        rom = "w" + rom
            out.append(rom)
            i += 1
            continue
        if _is_consonant(c):
            base = NUKTA_MAP.get(c, CONSONANTS[c]) if i + 1 < n and word[i + 1] == NUKTA else CONSONANTS[c]
            j = i + 1
            if j < n and word[j] == NUKTA:
                j += 1
            # vowel sign?
            if j < n and word[j] in VOWEL_SIGNS:
                out.append(base + VOWEL_SIGNS[word[j]])
                i = j + 1
                continue
            # virama -> half consonant, no vowel
            if j < n and word[j] == VIRAMA:
                out.append(base)
                i = j + 1
                continue
            # anusvara / chandrabindu after inherent a
            if j < n and word[j] in (ANUSVARA, CHANDRABINDU):
                out.append(base + "an")
                i = j + 1
                continue
            # inherent 'a': keep or drop (schwa deletion)
            is_word_final = (j >= n)
            if is_word_final:
                # word-final schwa dropped
                out.append(base)
                i = j
                continue
            # next char is a consonant?
            if j < n and _is_consonant(word[j]):
                # next syllable carries a vowel (sign / inherent / anusvara)
                k = j + 1
                if k < n and word[k] == NUKTA:
                    k += 1
                next_has_vowel = True
                if k >= n:
                    # next consonant is word-final: its schwa is dropped,
                    # so it carries no vowel and this syllable is closed
                    next_has_vowel = False
                elif k < n and word[k] == VIRAMA:
                    next_has_vowel = False
                if next_has_vowel and i != first_cons_idx:
                    # medial open syllable -> drop schwa
                    out.append(base)
                else:
                    out.append(base + "a")
                i = j
                continue
            # next char is a vowel sign on this consonant already handled;
            # otherwise keep the inherent 'a'
            out.append(base + "a")
            i = j
            continue
        # anusvara / chandrabindu standing alone after a vowel
        if c in (ANUSVARA, CHANDRABINDU):
            out.append("n")
            i += 1
            continue
        # Devanagari danda (sentence stop) -> full stop
        if c in ("\u0964", "\u0965"):
            out.append(".")
            i += 1
            continue
        # anything else (digits, punctuation, spaces) passes through
        out.append(c)
        i += 1
    roman = "".join(out)
    # contractions: long vowel pairs across a syllable boundary read as
    # diphthongs (bhai, koi, kai, jau)
    for a, b in (("aaee", "ai"), ("aaoo", "au"), ("aee", "ai"),
                 ("aoo", "au"), ("oee", "oi"), ("ooo", "ou")):
        roman = roman.replace(a, b)
    return roman


def devanagari_to_roman(text: str) -> str:
    """Romanize a whole string, word by word, keeping spaces/punctuation."""
    import re
    # Dandas are sentence stops, not part of a word: turn them into
    # full stops first so the final schwa is dropped correctly.
    text = text.replace("\u0964", ".").replace("\u0965", ".")
    def repl(m):
        return _romanize_word(m.group(0))
    # split into words (Devanagari runs) and everything else
    return re.sub(r"[\u0900-\u097f]+", repl, text)


if __name__ == "__main__":
    tests = [
        "भाई ना बातचीत कैसे हैं आप सभी लोग वेलकम बैक टू अनदर वीडियो",
        "करता कमल बात लोग सभी",
        "मैं अभी अपने शहर के एक बहुत ही ऊंचे टावर पे चढ़ा हुआ हूं",
        "ग्रीन शूज खरीदे थे",
        "ज़्यादा फ़िल्म",
    ]
    for t in tests:
        print(t, "->", devanagari_to_roman(t))
