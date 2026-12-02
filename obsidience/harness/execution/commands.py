"""Literal single-command recognition; the capability core still owns effects."""
from __future__ import annotations

from functools import lru_cache
import re

from hassil import Intents, recognize_all

from ..capabilities.lights.set import TARGETS, fixture_names


@lru_cache(maxsize=1)
def _clock_intents():
    return Intents.from_dict({
        'language': 'en',
        'intents': {'LocalTime': {'data': [{'sentences': [
            '[please] what time is it [now|right now] [please]',
            '[please] (what is|what\'s) the [current|local] time [please]',
            '[please] (tell me|can you tell me) (the [current|local] time|what time it is) [please]',
        ]}]}},
    })


def _clock_command(text):
    # This finite informational grammar may end in a question mark. Do not
    # loosen punctuation or clause checks for commands that change devices.
    text = text.rstrip('?')
    if not re.fullmatch(r"[a-z' ]+", text):
        return None
    if not any(recognize_all(text, _clock_intents())):
        return None
    from ..conversation.context_bindings import local_clock
    return {'name': 'task.complete', 'args': {
        'status': 'completed', 'summary': f"It is {local_clock()['time']}."}}


_LIGHT_DIM_LEVEL = 25
_LIGHT_BRIGHTEN_LEVEL = 100
_LIGHT_COLORS = (
    ('warm', 'warm'),
    ('extra warm', 'extra warm'),
    ('warmest', 'warmest'),
    ('cozy', 'cozy'),
    ('candle', 'candle'),
    ('candlelight', 'candlelight'),
    ('warm white', 'warm white'),
    ('soft white', 'warm white'),
    ('neutral', 'neutral white'),
    ('neutral white', 'neutral white'),
    ('white', 'neutral white'),
    ('daylight', '5500K'),
    ('cool', 'cool white'),
    ('cool white', 'cool white'),
    ('amber', 'amber'),
    ('red', 'red'),
    ('orange', 'orange'),
    ('yellow', 'yellow'),
    ('gold', 'gold'),
    ('green', 'green'),
    ('cyan', 'cyan'),
    ('teal', 'teal'),
    ('blue', 'blue'),
    ('indigo', 'indigo'),
    ('purple', 'purple'),
    ('violet', 'violet'),
    ('magenta', 'magenta'),
    ('pink', 'pink'),
    ('lavender', 'lavender'),
    ('coral', 'coral'),
)


@lru_cache(maxsize=1)
def _light_intents(names):
    values = [{'in': alias, 'out': target} for target, aliases in names for alias in aliases]
    colors = [{'in': spoken, 'out': value} for spoken, value in _LIGHT_COLORS]
    return Intents.from_dict({
        'language': 'en',
        'lists': {
            'target': {'values': values},
            'state': {'values': ['on', 'off']},
            'brightness': {'range': {'from': 1, 'to': 100}},
            'color': {'values': colors},
        },
        'intents': {
            'LightPower': {'data': [{'sentences': [
                '[please] {target} {state} [please]',
                '[(can|could) you] [please] (turn|switch) {state} {target} [please]',
                '[(can|could) you] [please] (turn|switch) {target} {state} [please]',
            ]}]},
            'LightBrightness': {'data': [{'sentences': [
                '[(can|could) you] [please] (set|turn|dim|brighten) {target} [brightness] (to|at) {brightness} percent [please]',
                '[(can|could) you] [please] set [the] brightness (of|on) {target} to {brightness} percent [please]',
                '[please] {target} [to|at] {brightness} percent [brightness] [please]',
            ]}]},
            'LightDim': {'data': [{'sentences': [
                '[(can|could) you] [please] dim {target} [please]',
            ]}]},
            'LightBrighten': {'data': [{'sentences': [
                '[(can|could) you] [please] brighten {target} [please]',
            ]}]},
            'LightColor': {'data': [{'sentences': [
                '[(can|could) you] [please] (set|turn|change|make) {target} [to] {color} [please]',
                '[please] {target} [to] {color} [please]',
            ]}]},
        },
    })


def _light_command(text):
    choices = set()
    names = tuple((target, row['aliases']) for target, row in fixture_names().items())
    for result in recognize_all(text, _light_intents(names)):
        target = result.entities.get('target')
        if target is None or target.value not in TARGETS:
            return None
        intent = result.intent.name
        if intent == 'LightPower':
            state = result.entities.get('state')
            if state is None or state.value not in ('on', 'off'):
                return None
            choices.add((('target', target.value), ('state', state.value)))
        elif intent == 'LightBrightness':
            level = result.entities.get('brightness')
            if level is None or not 1 <= int(level.value) <= 100:
                return None
            choices.add((('target', target.value), ('brightness', int(level.value))))
        elif intent == 'LightDim':
            choices.add((('target', target.value), ('brightness', _LIGHT_DIM_LEVEL)))
        elif intent == 'LightBrighten':
            choices.add((('target', target.value), ('brightness', _LIGHT_BRIGHTEN_LEVEL)))
        elif intent == 'LightColor':
            color = result.entities.get('color')
            if color is None or not isinstance(color.value, str):
                return None
            choices.add((('target', target.value), ('color', color.value)))
        else:
            return None
        if len(choices) > 1:
            return None
    if not choices:
        return None
    return {'name': 'lights.set', 'args': dict(choices.pop())}


@lru_cache(maxsize=1)
def _media_intents():
    return Intents.from_dict({
        'language': 'en',
        'lists': {
            'media': {'values': ['music', 'audio', 'video', 'playback', 'youtube',
                                 'youtube video', 'jazz', 'jazz music']},
        },
        'intents': {
            'PauseMedia': {'data': [{'sentences': [
                '[please] (pause|stop) [the] {media} [please]',
                '[please] stop playing [please]',
            ]}]},
            'PausePlayingMedia': {'data': [{'sentences': [
                '[please] (stop|pause) playing [the] {media} [please]',
            ]}]},
        },
    })


def _media_command(text):
    # Only complete phrases in the finite grammar enter this lane. Other titles
    # and any extra clauses require ordinary generation. Named media filters
    # fresh metadata only; it never chooses a bus or method.
    choices = set()
    for result in recognize_all(text, _media_intents()):
        entity = result.entities.get('media')
        query = str(entity.value) if entity else ''
        if query in {'music', 'audio', 'video', 'playback'}:
            query = ''
        elif query == 'youtube video':
            query = 'youtube'
        elif query == 'jazz music':
            query = 'jazz'
        choices.add(query)
    if len(choices) != 1:
        return None
    return {'name': 'media.pause', 'args': {'query': choices.pop()}}


_MUSIC_GENRES = frozenset({
    'synthwave', 'synth wave', 'retrowave', 'vaporwave', 'lofi', 'lo fi',
    'jazz', 'ambient', 'classical', 'techno', 'trance', 'house', 'disco',
    'hip hop', 'hiphop', 'rock', 'pop', 'country', 'reggae', 'drum and bass',
})


# Each literal TV media phrase maps to one target state the TV reads back.
_TV_ACTIONS = {'TVPause': 'pause', 'TVPlay': 'resume', 'TVMute': 'mute', 'TVUnmute': 'unmute'}


@lru_cache(maxsize=1)
def _tv_intents():
    tv = '[the] (tv|television)'
    media = '(playback|video|show|movie)'
    audio = '(audio|sound|volume)'
    return Intents.from_dict({
        'language': 'en',
        'lists': {
            'state': {'values': ['on', 'off']},
            'direction': {'values': ['up', 'down']},
            'volume_verb': {'values': [
                {'in': 'raise', 'out': 'up'}, {'in': 'increase', 'out': 'up'},
                {'in': 'lower', 'out': 'down'}, {'in': 'decrease', 'out': 'down'},
            ]},
            'volume_adj': {'values': [
                {'in': 'louder', 'out': 'up'},
                {'in': 'quieter', 'out': 'down'}, {'in': 'softer', 'out': 'down'},
            ]},
            # Digits or words: "15", "fifteen", "twenty five".
            'level': {'range': {'from': 0, 'to': 100}},
        },
        'intents': {
            'TVLevel': {'data': [{'sentences': [
                f'[please] [set|turn] {tv} volume [to] {{level}} [percent] [please]',
                f'[please] [set|turn] [the] volume [to] {{level}} [percent] on {tv} [please]',
            ]}]},
            'TVPower': {'data': [{'sentences': [
                '[please] [the] (tv|television) {state} [please]',
                '[please] (turn|switch) {state} [the] (tv|television) [please]',
                '[please] (turn|switch) [the] (tv|television) {state} [please]',
            ]}]},
            'TVPause': {'data': [{'sentences': [
                f'[please] pause {tv} [{media}] [please]',
                f'[please] pause [the] {media} on {tv} [please]',
            ]}]},
            'TVPlay': {'data': [{'sentences': [
                f'[please] play {tv} [please]',
                f'[please] (resume|unpause) {tv} [{media}] [please]',
                f'[please] (resume|unpause) [the] {media} on {tv} [please]',
            ]}]},
            'TVMute': {'data': [{'sentences': [
                f'[please] mute {tv} [{audio}] [please]',
                f'[please] mute [the] {audio} on {tv} [please]',
            ]}]},
            'TVUnmute': {'data': [{'sentences': [
                f'[please] unmute {tv} [{audio}] [please]',
                f'[please] unmute [the] {audio} on {tv} [please]',
            ]}]},
            'TVVolume': {'data': [{'sentences': [
                f'[please] [turn] {tv} volume {{direction}} [please]',
                f'[please] turn {tv} {{direction}} [please]',
                f'[please] turn {{direction}} {tv} [volume] [please]',
                f'[please] [turn] [the] volume {{direction}} on {tv} [please]',
                f'[please] turn {{direction}} [the] volume on {tv} [please]',
                f'[please] {{volume_verb}} {tv} volume [please]',
                f'[please] {{volume_verb}} [the] volume on {tv} [please]',
                f'[please] make {tv} {{volume_adj}} [please]',
            ]}]},
        },
    })


def _tv_command(text):
    choices = set()
    for result in recognize_all(text, _tv_intents()):
        name = result.intent.name
        if name == 'TVPower':
            choices.add((('action', result.entities['state'].value),))
        elif name == 'TVLevel':
            choices.add((('action', 'volume'), ('level', int(result.entities['level'].value))))
        elif name == 'TVVolume':
            direction = (result.entities.get('direction')
                         or result.entities.get('volume_verb')
                         or result.entities.get('volume_adj'))
            if direction is None:
                return None
            choices.add((('action', 'volume_' + direction.value),))
        else:
            choices.add((('action', _TV_ACTIONS[name]),))
    return {'name': 'tv.control', 'args': dict(choices.pop())} if len(choices) == 1 else None


def recognize_command(objective, allowed):
    """Return one complete registered call, or ordinary native generation.

    Light targets are literal. Named media is only a current metadata filter.
    Quoted, conditional, negated and compound requests fall through.
    """
    if not isinstance(objective, str) or len(objective) > 100:
        return None
    # A question mark can make a bare state phrase informational. Preserve it
    # so the native conversation decides; ASR terminal periods remain accepted.
    text = ' '.join(objective.casefold().split()).rstrip('.!')
    if 'task.complete' in allowed and (clock := _clock_command(text)) is not None:
        return clock
    # Normalize numeric percentages ("50%" -> "50 percent") before the closed
    # character check so stray percent signs still fail closed.
    text = re.sub(r'(\d)\s*%', r'\1 percent', text)
    # Fixture aliases may contain digits, hyphens and possessive apostrophes.
    # Quotes, questions and additional clauses still must match the whole grammar.
    if not re.fullmatch(r"[a-z0-9_ '-]+", text):
        return None
    if 'tv.control' in allowed and (tv := _tv_command(text)) is not None:
        return tv
    if 'media.pause' in allowed and (media := _media_command(text)) is not None:
        return media
    if 'lights.set' not in allowed:
        return None
    return _light_command(text)


def _media_selection(selected: object) -> dict:
    from uuid import UUID
    if not isinstance(selected, dict) or set(selected) != {'item_id', 'media_source_id', 'source_revision'}:
        raise ValueError('Choose the exact selected catalogue source')
    try:
        item = UUID(selected['item_id']).hex
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Invalid catalogue item') from None
    if (not isinstance(selected['media_source_id'], str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', selected['media_source_id'])
            or not isinstance(selected['source_revision'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', selected['source_revision'])):
        raise ValueError('Invalid catalogue source revision')
    return {**selected, 'item_id': item}


def owner_media_command(value: object) -> dict:
    """Closed native owner UI protocol. It grants no Tools or identity."""
    import math
    from uuid import UUID
    if not isinstance(value, dict):
        raise ValueError('Media command must be an object')
    try:
        request_id = str(UUID(value['request_id']))
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ValueError('Media command requires one request UUID') from None
    operation = value.get('operation')
    if operation in ('acquire', 'refresh_source'):
        if (set(value) != {'request_id', 'operation', 'preview_token'}
                or not isinstance(value.get('preview_token'), str)
                or not re.fullmatch(r'[0-9a-f]{32}', value['preview_token'])):
            raise ValueError('Source operation requires one exact, unexpired source choice')
        return {'request_id': request_id, 'operation': operation, 'preview_token': value['preview_token']}
    if operation == 'play_season':
        if (set(value) != {'request_id', 'operation', 'destination', 'imdb_id', 'season', 'mode'}
                or value.get('destination') != 'tv'
                or not isinstance(value.get('imdb_id'), str)
                or not re.fullmatch(r'tt[0-9]{7,10}', value['imdb_id'])
                or type(value.get('season')) is not int or not 1 <= value['season'] <= 99
                or value.get('mode') not in ('first', 'next_unwatched')):
            raise ValueError('Season playback requires an exact series, season and playback mode')
        return {**value, 'request_id': request_id}
    if operation == 'server':
        if set(value) not in ({'request_id', 'operation'}, {'request_id', 'operation', 'selection'}):
            raise ValueError('Invalid media server command')
        return {'request_id': request_id, 'operation': operation, **(
            {'selection': _media_selection(value['selection'])} if 'selection' in value else {})}
    if operation == 'cast':
        # One YouTube video from the browser, by tv.control's own link rule; only its id is kept.
        from urllib.parse import urlsplit
        from ..capabilities.tv.control import youtube_id
        url = value.get('url')
        video = youtube_id(url) if isinstance(url, str) and len(url) <= 300 else None
        if (value.get('destination') != 'tv' or video is None
                or set(value) not in ({'request_id', 'operation', 'destination', 'url'},
                                      {'request_id', 'operation', 'destination', 'url', 'start'})):
            raise ValueError('Cast takes one YouTube video link for the registered TV')
        live = urlsplit(url).path.startswith('/live/')
        if 'start' in value and (type(value['start']) is not int or not 0 <= value['start'] <= 86400 or live):
            raise ValueError('Cast start must be whole seconds between 0 and 86400 of a video, not a live stream')
        return {'request_id': request_id, 'operation': operation, 'destination': 'tv',
                'url': ('https://www.youtube.com/live/' if live else 'https://www.youtube.com/watch?v=') + video,
                **({'start': value['start']} if 'start' in value else {})}
    if operation not in {'play', 'pause', 'resume', 'seek', 'stop'} or value.get('destination') != 'tv':
        raise ValueError('Choose the registered TV destination and one media operation')
    expected = {'request_id', 'operation', 'destination', 'selection'} if operation == 'play' else {
        'request_id', 'operation', 'destination', 'generation', 'source'} | ({'position'} if operation == 'seek' else set())
    if set(value) != expected and not (operation == 'play' and set(value) == expected | {'resume'}):
        raise ValueError('Invalid media command fields')
    result = {**value, 'request_id': request_id}
    if operation == 'play':
        if type(value.get('resume', False)) is not bool:
            raise ValueError('Saved resume must be a boolean')
        result['resume'] = value.get('resume', False)
        result['selection'] = _media_selection(value['selection'])
    else:
        source = value['source']
        fields = {'provider', 'root_id', 'revision', 'catalogue_instance', 'item_id', 'media_source_id', 'source_revision'}
        if (not isinstance(value['generation'], str) or not re.fullmatch(r'[0-9a-f]{32}', value['generation'])
                or not isinstance(source, dict) or set(source) != fields or source['provider'] != 'local'
                or any(not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', v)
                       for v in source.values())
                or not re.fullmatch(r'[0-9a-f]{64}', source['revision'])
                or not re.fullmatch(r'[0-9a-f]{64}', source['source_revision'])):
            raise ValueError('Control requires the observed local generation and exact source')
        result['source'] = dict(source)
        if operation == 'seek' and (type(value['position']) not in (int, float)
                                   or not math.isfinite(value['position']) or not 0 <= value['position'] <= 86400):
            raise ValueError('Seek position must be between 0 and 86400 seconds')
    return result


def owner_media_text(command: dict) -> str:
    return ('Refresh catalogue visibility for the exact already registered source.' if command['operation'] == 'refresh_source' else
            f"Play season {command['season']} of series {command['imdb_id']} on the registered TV using {command['mode']}."
                if command['operation'] == 'play_season' else
            'Register the exact source selected in the Media pane in the library.' if command['operation'] == 'acquire' else
            'Open the selected library item in Jellyfin.' if command['operation'] == 'server' and command.get('selection') else
            'Open the configured media server.' if command['operation'] == 'server' else
            'Resume the selected library source from its saved position on the registered TV.'
                if command['operation'] == 'play' and command.get('resume') else
            'Play the selected library source on the registered TV.' if command['operation'] == 'play' else
            f"Play the YouTube video {command['url']} from the browser on the registered TV"
                + (f" from {command['start']} seconds." if command.get('start') else '.')
                if command['operation'] == 'cast' else
            f"{command['operation'].capitalize()} the observed library playback on the registered TV.")
