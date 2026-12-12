"""Deterministic fixes for words the offline recogniser reliably mishears.

Only the assistant's own name and, when the user has set it in config.toml, their home place are corrected.
Everything else passes through unchanged. Typed text never goes through this module.
"""

from __future__ import annotations

import re

from . import userconfig

NAME = 'Nori'

# Greeting words as the recogniser actually produced them for "Hi Nori" (desk check, 2026-11-26).
GREETINGS = {'hi': 'Hi', 'hey': 'Hey', 'hello': 'Hello', 'hay': 'Hey', 'high': 'Hi', 'hry': 'Hi', 'h': 'Hi',
             'hiya': 'Hi', 'yo': 'Yo'}
# One word after a greeting is almost always the person being greeted, so a name-like word there is Nori.
# These ordinary words are left alone.
NOT_A_NAME = frozenset('''there everyone everybody all guys folks again friend buddy mate team world sir man dude
bro you anyone everything morning evening afternoon night how yes no ok okay'''.split())
NAME_VARIANTS = re.compile(r"\b(?:norie|nory|norry|norri|noory|nouri|norey|naury|lorie|nore)\b", re.I)
GREETING_NAME = re.compile(r"^\s*(?P<greet>" + '|'.join(GREETINGS) + r")\b[\s,.!-]*(?P<name>[A-Za-z']{2,10})[\s.!?]*$", re.I)
LONE_GREETING = re.compile(r"^\s*hry[\s.!?]*$", re.I)

# Known mishearings of a home place, keyed by its first word in lower case. "Perth" is heard as berth, purth
# or birth; a place after a locative word is a place, not a berth. Add other places here as they turn up.
MISHEARD_PLACES = {'perth'}
PLACE_WORDS = r'(?:berth|purth|pearth|perf)'
PLACE_AFTER_PREPOSITION = re.compile(r'\b(?P<prep>in|at|for|near|around|from|to|of)\s+' + PLACE_WORDS + r'\b', re.I)
PLACE_BEFORE_TOPIC = re.compile(r'\b' + PLACE_WORDS + r"(?=\s+(?:weather|forecast|today|tomorrow|tonight|temperature|time)\b)", re.I)
WEATHER = re.compile(r'\b(?:weather|forecast|temperature|rain|raining|sunny|hot|cold|humid|wind|windy)\b', re.I)
BIRTH_AFTER_PREPOSITION = re.compile(r'\b(?P<prep>in|at|for|near|around)\s+birth\b', re.I)


def _home_word() -> str:
    """The first word of the configured home place, if it is one this module knows how to repair."""
    word = userconfig.home_place().split(',')[0].strip()
    return word if word.casefold() in MISHEARD_PLACES else ''


def correct(text: str) -> str:
    """Return text with the assistant's name and the home place repaired."""
    if LONE_GREETING.match(text):
        return f'Hi {NAME}'
    match = GREETING_NAME.match(text)
    if match and match['name'].casefold() not in NOT_A_NAME and match['name'].casefold() != NAME.casefold():
        text = f"{GREETINGS[match['greet'].casefold()]} {NAME}"
    text = NAME_VARIANTS.sub(NAME, text)
    HOME_PLACE = _home_word()
    if not HOME_PLACE:
        return text
    text = PLACE_AFTER_PREPOSITION.sub(lambda m: f"{m['prep']} {HOME_PLACE}", text)
    text = PLACE_BEFORE_TOPIC.sub(HOME_PLACE, text)
    if WEATHER.search(text):
        text = BIRTH_AFTER_PREPOSITION.sub(lambda m: f"{m['prep']} {HOME_PLACE}", text)
    return text
