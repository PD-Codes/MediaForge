import os
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from ...config import (
    MEDIAFORGE_EPISODE_PATTERN,
    GLOBAL_SESSION,
    LANG_KEY_MAP,
    INVERSE_LANG_LABELS,
    NAMING_TEMPLATE,
    aniworld_saved_url,
    logger,
)
from ..common.page_cache import fetch_page
from ...extractors import provider_functions
from ..common import ProviderData, check_downloaded
from ..common.common import (
    download as episode_download,
)
from ..common.common import (
    syncplay as episode_syncplay,
)
from ..common.common import (
    watch as episode_watch,
)


# AniWorld splits long-running shows into site-side "seasons" while the show
# itself keeps one continuous count, and appends that absolute number to the
# episode title:
#
#   "A Promise Between Men! Luffy and the Whale Vow to Meet Again! [Episode 063]"
#
# The season page lists that same episode as "Folge 2" of "Staffel 2", so the
# naming template renders it S02E002 -- while every metadata source (and the
# user's own library) knows it as episode 63. The `aniworld_absolute_episodes`
# setting opts into naming files after the marker instead.
#
# "Folge" is accepted next to "Episode" because the marker follows the title
# language of the row it sits in.
_ABSOLUTE_EPISODE_RE = re.compile(
    r"\[\s*(?:Episode|Folge)\s*(\d{1,4})\s*\]", re.IGNORECASE
)

# None is a real, cacheable result here ("this episode carries no marker"), so
# the unset state needs its own sentinel. Without it every access would re-parse
# and -- for episodes built from a bare URL, where the titles are lazy -- refetch
# the episode page.
_UNSET = object()


def _get_setting(key, default="0"):
    """Read an app setting without importing the web stack at module import.

    Mirrors models/common/dupecheck._get_setting: models.* also runs from the
    CLI, where web.db (and Flask with it) may not import at all.
    """
    try:
        from ...web.db import get_setting
    except Exception:
        try:
            from mediaforge.web.db import get_setting
        except Exception:
            return default
    try:
        return get_setting(key, default)
    except Exception:
        return default


def absolute_episode_numbering_enabled():
    """True when file names should follow AniWorld's "[Episode NNN]" marker.

    Opt-in and off by default on purpose: it changes file names, and an existing
    library built with season-relative numbers must not silently end up split
    across two numbering schemes.
    """
    return str(
        _get_setting(
            "aniworld_absolute_episodes",
            os.environ.get("MEDIAFORGE_ANIWORLD_ABSOLUTE_EPISODES", "0"),
        )
    ) == "1"


def parse_absolute_episode_number(*titles):
    """Return the absolute episode number from an AniWorld title, or None.

    Most series carry no marker at all, so None is the normal case and callers
    must fall back to the season-relative number rather than treat it as an
    error. Titles are tried in the order given.
    """
    for title in titles:
        if not title:
            continue
        match = _ABSOLUTE_EPISODE_RE.search(str(title))
        if not match:
            continue
        try:
            value = int(match.group(1))
        except ValueError:
            continue
        if value > 0:
            return value
    return None



class AniworldVerificationRequired(ValueError):
    """AniWorld's player requires verification before returning the hoster."""


class AniworldEpisode:
    """
    Represents a single episode (or movie entry) of an AniWorld anime series.

    Parameters:
        url:                Required. The AniWorld URL for this episode, e.g.,
                            https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1
        series:             The parent series object.
        season:             The parent season object this episode belongs to.
        episode_number:     Optional. The episode index within the season; generated when creating a season object.
        title_de:           Optional. The German episode title; generated when creating a season object.
        title_en:           Optional. The English episode title; generated when creating a season object.
        selected_path:      Optional. The chosen path; provided in cases such as using a menu.
        selected_language:  Optional. The chosen language; provided in cases such as using a menu.
        selected_provider:  Optional. The chosen provider; provided in cases such as using a menu.

    Attributes (Example):
        url:                    "https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1"
        series:                 <AniworldSeries object>
        season:                 <AniworldSeason object>

        title_de:               "Ich habe endlich eine Freundin!"
        title_en:               "I Got a Girlfriend!"
        episode_number:         1
        absolute_episode_number: None   # 63 for a title ending in "[Episode 063]"
        file_episode_number:    1       # 63 when absolute numbering is enabled
        file_number_candidates: ((1, 1),)  # names a file for this episode may have
        provider_data:          ProviderData({(<Audio.GERMAN: 'German'>, <Subtitles.NONE: 'None'>): {'VOE': 'https://aniworld.to/redirect/2526098', 'Filemoon': 'https://aniworld.to/redirect/2883363', 'Vidmoly': 'https://aniworld.to/redirect/3028732'}, (<Audio.JAPANESE: 'Japanese'>, <Subtitles.ENGLISH: 'English'>): {'VOE': 'https://aniworld.to/redirect/1791080', 'Filemoon': 'https://aniworld.to/redirect/2883251', 'Vidmoly': 'https://aniworld.to/redirect/3674098'}, (<Audio.JAPANESE: 'Japanese'>, <Subtitles.GERMAN: 'German'>): {'VOE': 'https://aniworld.to/redirect/1791211', 'Filemoon': 'https://aniworld.to/redirect/2883481', 'Vidmoly': 'https://aniworld.to/redirect/3028797'}})

        selected_path:          "/Users/phoenixthrush/Downloads"
        selected_language:      "German Dub"
        selected_provider:      "VOE"

        redirect_url:           "https://aniworld.to/redirect/2526098"
        provider_url:           "https://voe.sx/e/brrfb6svahr0"
        stream_url:             "https://cdn-9hkqbevdlsunmsrc.edgeon-bandwidth.com/engine/hls2-c/01/11265/brrfb6svahr0_,n,l,.urlset/master.m3u8?t=7H-ROabLHNhRW7YUk7ukuV3gtpx-WPTn0Lhl9ZYwqkk&s=1768754148&e=14400&f=56328906&node=j9A3uKlh9EJIvaW3p3v65VuzDBUEiinc24sqRscdXcg=&i=185.213&sp=2500&asn=39351&q=n,l&rq=F2b2aGFqiQE6hVBHR3zxjsqBxOeHRuB3Setre8LO"

        self._base_folder:      /Users/phoenixthrush/Downloads/Highschool DxD (2012-2018) [imdbid-tt2230051]
        self._folder_path:      /Users/phoenixthrush/Downloads/Highschool DxD (2012-2018) [imdbid-tt2230051]/Season 01
        self._file_name:        Highschool DxD S01E01
        self._file_extension:   mkv
        self._episode_path:     /Users/phoenixthrush/Downloads/Highschool DxD (2012-2018) [imdbid-tt2230051]/Season 01/Highschool DxD S01E01.mkv

        is_movie                false
        is_downloaded           {'exists': False, 'video_langs': set(), 'audio_langs': set()}

        skip_times:             {'found': True, 'results': [{'interval': {'start_time': 123.014, 'end_time': 213.014}, 'skip_type': 'op', 'skip_id': '1fd0d19a-4332-479e-9e3d-03e9b293db6a', 'episode_length': 1422.0416}, {'interval': {'start_time': 1187.09, 'end_time': 1277.09}, 'skip_type': 'ed', 'skip_id': '17a28c6e-5104-4142-9334-b57dbd024425', 'episode_length': 1422.0416}]}

        _html:                  "<!doctype html>[...]"

    Methods:
        download()
        watch()
        syncplay()

        # e.g. provider_link(language=(Audio.GERMAN, Subtitles.NONE), provider="VOE")
        provider_link(language=None, provider=None)

    Used by:
        mediaforge.providers (Provider(name="AniWorld", episode_cls=AniworldEpisode));
        web/routes/search.py reads the `is_movie` flag via getattr(episode, "is_movie", False)
        to decide whether to skip the live-availability check (movies only).
    """

    def __init__(
        self,
        url=None,
        series=None,
        season=None,
        episode_number=None,
        title_de=None,
        title_en=None,
        selected_path=None,
        selected_language=None,
        selected_provider=None,
        listed_languages=None,
    ):
        if not self.is_valid_aniworld_episode_url(url):
            raise ValueError(f"Invalid AniWorld episode URL: {url}")

        self.url = aniworld_saved_url(url)
        self._series = series
        self._season = season
        self.listed_languages = listed_languages or []
        self.interactive_verification = False

        self.__title_de = title_de
        self.__title_en = title_en
        self.__episode_number = episode_number

        self.__selected_path_param = selected_path
        self.__selected_language_param = selected_language
        self.__selected_provider_param = selected_provider

        self.__provider_data = None

        self.__selected_path = None
        self.__selected_language = None
        self.__selected_provider = None

        self.__redirect_url = None
        self.__provider_url = None

        # https://jellyfin.org/docs/general/server/media/shows/#organization
        self.__base_folder = None
        self.__folder_path = None
        self.__file_name = None
        self.__file_extension = None
        self.__episode_path = None

        self.__is_movie = None
        self.__is_downloaded = None

        self.__absolute_episode_number = _UNSET
        self.__file_episode_number = None

        self.__skip_times = None

        self.__html = None

    @staticmethod
    def is_valid_aniworld_episode_url(url):
        """
        Checks if the URL is a valid AniWorld episode URL.
        """

        # https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1
        # or
        # https://aniworld.to/anime/stream/highschool-dxd/filme/film-1

        url = url.strip()

        return bool(MEDIAFORGE_EPISODE_PATTERN.match(url))

    @property
    def redirect_url(self):
        """The AniWorld /redirect/<id> URL for the selected language+provider pair."""
        if self.__redirect_url is None:
            link = self.provider_link()
            if link is None:
                raise ValueError(
                    f"Language '{self.selected_language}' with provider "
                    f"'{self.selected_provider}' is not available for "
                    f"episode: {self.url}"
                )
            self.__redirect_url = link
        return self.__redirect_url

    @property
    def provider_url(self):
        """Follow the redirect_url to the actual hoster page (e.g. voe.sx/e/...)."""
        if self.__provider_url is None:
            from ...mirrors import site_for_url

            resp = GLOBAL_SESSION.get(self.redirect_url)
            if resp.status_code >= 400:
                raise ValueError(f"AniWorld hoster link failed (HTTP {resp.status_code})")
            hoster = resp.url
            if site_for_url(hoster) == "aniworld":
                if "frameBridge" not in resp.text:
                    raise ValueError(f"AniWorld did not return a hoster for {self.url}")
                from ...playwright import captcha

                hoster = None
                if self.interactive_verification or getattr(captcha._local, "queue_id", None) is not None:
                    # .get(): an unknown label must end in "verification
                    # required", not in a bare KeyError naming the label.
                    hoster = captcha.verify_aniworld_player(
                        self._current_url, self.selected_provider,
                        INVERSE_LANG_LABELS.get(self.selected_language, ""),
                    )
                if not hoster:
                    raise AniworldVerificationRequired("Complete verification in AniWorld's player.")
            self.__provider_url = hoster
        return self.__provider_url

    @property
    def stream_url(self):
        """Resolve the direct (playable) stream URL. The extractor is chosen by
        the actually-resolved provider_url host (see extractors.get_direct_link_for),
        not the AniWorld hoster label: mirrored labels such as Vidara/Vidavaca
        frequently point at another hoster's embed (e.g. voe.sx), which would
        otherwise run the wrong extractor."""
        from ...extractors import get_direct_link_for
        return get_direct_link_for(self.provider_url, self.selected_provider)

    # TODO: add this into a common base class
    @property
    def _base_folder(self):
        if self.__base_folder is None:
            naming_template = os.getenv("MEDIAFORGE_NAMING_TEMPLATE", NAMING_TEMPLATE)
            parts = naming_template.split("/")
            if len(parts) <= 1:
                self.__base_folder = Path(self.selected_path)
            else:
                folder_str = parts[0].format(
                    title=self.series.title_cleaned,
                    year=self.series.release_year,
                    imdbid=self.series.imdb,
                    season=f"{self.season.season_number:02d}",
                    episode=f"{self.file_episode_number:03d}",
                    language=self.selected_language,
                )
                self.__base_folder = Path(self.selected_path) / folder_str.strip()
        return self.__base_folder

    @property
    def _folder_path(self):
        if self.__folder_path is None:
            naming_template = os.getenv("MEDIAFORGE_NAMING_TEMPLATE", NAMING_TEMPLATE)
            parts = naming_template.split("/")
            if len(parts) <= 2:
                # No season subfolder (template is "file" or "folder/file")
                self.__folder_path = self._base_folder
            else:
                folder_str = parts[1].format(
                    title=self.series.title_cleaned,
                    year=self.series.release_year,
                    imdbid=self.series.imdb,
                    season=f"{self.season.season_number:02d}",
                    episode=f"{self.file_episode_number:03d}",
                    language=self.selected_language,
                )
                self.__folder_path = self._base_folder / folder_str
        return self.__folder_path

    @property
    def _file_name(self):
        if self.__file_name is None:
            naming_template = os.getenv("MEDIAFORGE_NAMING_TEMPLATE", NAMING_TEMPLATE)
            try:
                file_template = naming_template.split("/")[-1]
            except IndexError:
                file_template = f"{self.series.title_cleaned} S{self.season.season_number:02d}E{self.file_episode_number:03d}.mkv"

            # Remove extension
            if "." in file_template:
                file_template = ".".join(file_template.split(".")[:-1])

            # Replace %style% with {style} for compatibility
            file_template = file_template.replace("%title%", "{title}")
            file_template = file_template.replace("%year%", "{year}")
            file_template = file_template.replace("%imdbid%", "{imdbid}")
            file_template = file_template.replace("%season%", "{season}")
            file_template = file_template.replace("%episode%", "{episode}")
            file_template = file_template.replace("%language%", "{language}")

            self.__file_name = file_template.format(
                title=self.series.title_cleaned,
                year=self.series.release_year,
                imdbid=self.series.imdb,
                season=f"{self.season.season_number:02d}",
                episode=f"{self.file_episode_number:03d}",
                language=self.selected_language,
            )
        return self.__file_name

    @property
    def _file_extension(self):
        if self.__file_extension is None:
            naming_template = os.getenv("MEDIAFORGE_NAMING_TEMPLATE", NAMING_TEMPLATE)
            try:
                file_part = naming_template.split("/")[-1]
                if "." in file_part:
                    ext = file_part.rsplit(".", 1)[-1]
                    self.__file_extension = ext if ext else "mkv"
                else:
                    self.__file_extension = "mkv"
            except IndexError:
                self.__file_extension = "mkv"
        return self.__file_extension

    @property
    def _episode_path(self):
        if self.__episode_path is None:
            self.__episode_path = (
                self._folder_path / f"{self._file_name}.{self._file_extension}"
            )
        return self.__episode_path

    # END

    @property
    def title_de(self):
        if self.__title_de is None:
            self.__title_de = self.__extract_title_de()
        return self.__title_de

    @property
    def title_en(self):
        if self.__title_en is None:
            self.__title_en = self.__extract_title_en()
        return self.__title_en

    @property
    def episode_number(self):
        if self.__episode_number is None:
            self.__episode_number = self.__extract_episode_number()
        return self.__episode_number

    @property
    def season(self):
        if self._season is None:
            from .season import AniworldSeason

            if self.is_movie:
                # https://aniworld.to/anime/stream/masamune-kuns-revenge/filme
                movie_match = re.search(
                    r"^(https://aniworld\.to/anime/stream/[^/]+/filme)",
                    self.url,
                )
                if not movie_match:
                    raise ValueError(
                        f"Could not extract movie season from URL: {self.url}"
                    )
                season_url = movie_match.group(1)
            else:
                # https://aniworld.to/anime/stream/masamune-kuns-revenge/staffel-1
                season_match = re.search(
                    r"^(https://aniworld\.to/anime/stream/[^/]+/staffel-\d+)",
                    self.url,
                )
                if not season_match:
                    raise ValueError(f"Could not extract season from URL: {self.url}")
                season_url = season_match.group(1)

            self._season = AniworldSeason(season_url, series=self._series)

        return self._season

    @property
    def series(self):
        if self._series is None:
            from .series import AniworldSeries
            # Example URLs:
            # https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1
            # https://aniworld.to/anime/stream/highschool-dxd/filme/film-1

            # Regex to match up to /stream/<series-name>
            match = re.match(r"(https://aniworld\.to/anime/stream/[^/]+)", self.url)
            if match:
                series_url = match.group(1)
            else:
                # fallback to full URL if regex fails
                series_url = self.url

            self._series = AniworldSeries(series_url)

        return self._series

    @property
    def _current_url(self):
        url = self.url.replace("/anime/stream/", "/anime/", 1)
        return url.replace("/filme/film-", "/staffel-0/episode-", 1)

    @property
    def _html(self):
        if self.__html is None:
            logger.debug(f"fetching ({self.url})...")
            # Shared for a short while across episode objects (see page_cache).
            resp = fetch_page(GLOBAL_SESSION, self.url)
            if resp.status_code == 404 and self.is_movie:
                # The legacy film URL no longer redirects to the season-zero episode.
                resp = fetch_page(GLOBAL_SESSION, self._current_url)
            self.__html = resp.text
        return self.__html

    @property
    def provider_data(self):
        if self.__provider_data is None:
            raw = self.__extract_provider_data()
            self.__provider_data = ProviderData(raw)
        return self.__provider_data

    # Load Configuration Values

    @property
    def selected_path(self):
        if self.__selected_path is None:
            raw_path = self.__selected_path_param or os.getenv(
                "MEDIAFORGE_DOWNLOAD_PATH", str(Path.home() / "Downloads")
            )

            path = Path(raw_path).expanduser()

            if not path.is_absolute():
                path = Path.home() / path

            self.__selected_path = str(path)
        return self.__selected_path

    @selected_path.setter
    def selected_path(self, value):
        self.__selected_path_param = value
        self.__selected_path = None
        self.__base_folder = None
        self.__folder_path = None
        self.__episode_path = None

    @property
    def selected_language(self):
        if self.__selected_language is None:
            self.__selected_language = self.__selected_language_param or os.getenv(
                "MEDIAFORGE_LANGUAGE", "German Dub"
            )
        return self.__selected_language

    @selected_language.setter
    def selected_language(self, value):
        self.__selected_language_param = value
        self.__selected_language = None
        self.__redirect_url = None
        self.__provider_url = None
        self.__is_downloaded = None
        self.__base_folder = None
        self.__folder_path = None
        self.__episode_path = None
        self.__file_name = None

    @property
    def selected_provider(self):
        if self.__selected_provider is None:
            self.__selected_provider = self.__selected_provider_param or os.getenv(
                "MEDIAFORGE_PROVIDER", "VOE"
            )
        return self.__selected_provider

    ###

    @property
    def is_movie(self):
        """True if this episode is actually a movie entry (URL under /filme/film-N).
        AniWorld-only flag; s.to and hanime episodes have no equivalent."""
        if self.__is_movie is None:
            self.__is_movie = self.__extract_is_movie()
        return self.__is_movie

    @property
    def absolute_episode_number(self):
        """AniWorld's absolute episode number for this episode, or None.

        Parsed from the "[Episode 062]" marker the site appends to the episode
        title (see _ABSOLUTE_EPISODE_RE). Reports the raw fact regardless of the
        `aniworld_absolute_episodes` setting, so UI and metadata can read it
        without opting into the renaming.

        AniWorld-only; s.to, MegaKino and hanime episodes have no equivalent.
        """
        if self.__absolute_episode_number is _UNSET:
            self.__absolute_episode_number = parse_absolute_episode_number(
                self.title_en, self.title_de
            )
        return self.__absolute_episode_number

    @property
    def file_episode_number(self):
        """The episode number the folder path and file name are built from.

        Equals episode_number unless absolute numbering is switched on AND this
        episode actually carries a marker -- an episode without one keeps its
        season-relative number rather than being guessed at. Movies are never
        renumbered: /filme entries are counted per collection and carry no
        absolute marker.

        The season is NOT touched: the file stays under the season AniWorld
        lists the episode in, only the number becomes the continuous one --
        S02E062, not S01E062.

        Anything that matches episodes against files already on disk (the
        download list's "downloaded" badge, auto-sync's skip check) has to go
        through this, not episode_number -- otherwise a library named S02E062
        reads as "nothing downloaded" and gets fetched all over again. Other
        providers have no such property; call sites use
        getattr(ep, "file_episode_number", ep.episode_number).
        """
        if self.__file_episode_number is None:
            self.__file_episode_number = self.__resolve_file_episode_number()
        return self.__file_episode_number

    @property
    def file_number_candidates(self):
        """Every (season, episode) pair a file for this episode may carry.

        The setting decides what a NEW download is called. It says nothing about
        the library that is already there: switch absolute numbering on and every
        existing "One Piece S02E002.mkv" is suddenly looked for under S02E062,
        found missing, and downloaded a second time -- the whole show, in
        duplicate, under two numbering schemes.

        So "do I have this episode?" is answered with *either* name, while the
        file that gets written is always the current one (file_episode_number).
        The pair a new download would use comes first. Both pairs share the
        season, since only the episode number ever changes.

        Other providers have no such property; call sites fall back to
        ((ep.season.season_number, ep.episode_number),).
        """
        season = self.season.season_number
        pairs = [(season, self.file_episode_number)]

        site_pair = (season, self.episode_number)
        if site_pair not in pairs:
            pairs.append(site_pair)

        if not self.is_movie:
            try:
                absolute = self.absolute_episode_number
            except Exception:
                absolute = None
            if absolute and (season, absolute) not in pairs:
                pairs.append((season, absolute))

        return tuple(pairs)

    def __resolve_file_episode_number(self):
        """The episode number the file is named after."""
        if self.is_movie or not absolute_episode_numbering_enabled():
            return self.episode_number
        try:
            absolute = self.absolute_episode_number
        except Exception as exc:
            # Titles are lazy: for an episode built from a bare URL this touches
            # the network. A failure here must not take the download down with
            # it -- fall back to the site's own numbering.
            logger.debug(
                "absolute episode number unavailable for %s: %s", self.url, exc,
            )
            return self.episode_number
        return absolute or self.episode_number

    @property
    def is_downloaded(self):
        if self.__is_downloaded is None:
            self.__is_downloaded = check_downloaded(self._episode_path)
        return self.__is_downloaded

    @property
    def skip_times(self):
        """AniSkip opening/ending timestamps for this episode (None for movies).
        AniWorld-only; s.to episodes have no skip_times equivalent."""
        if self.__skip_times is None:
            self.__skip_times = self.__extract_skip_times()
        return self.__skip_times

    def __extract_episode_number(self):
        """
        Extract episode number.

        Returns:
            int: Episode number if found, otherwise None.
        """

        match = re.search(r"\d+(?!.*\d)", self.url)
        return int(match.group()) if match else None

    def __extract_title_de(self):
        """
        Extract German title from the episode page.

        Returns:
            str or None: German title if found, otherwise None.
        """

        html = self._html
        if not html:
            return None

        german_match = re.search(
            r'<span[^>]*class="(?:episodeGermanTitle|episode-title__main)"[^>]*>([^<]*)', html
        )

        if german_match:
            return german_match.group(1).strip()

        return None

    def __extract_title_en(self):
        """
        Extract English title from the episode page.

        Returns:
            str or None: English title if found, otherwise None.
        """

        html = self._html
        if not html:
            return None

        english_match = re.search(
            r'<(?:small|span)[^>]*class="(?:episodeEnglishTitle|episode-title__alt)"[^>]*>([^<]*)', html
        )
        if english_match:
            return english_match.group(1).strip()

        return None

    def provider_link(self, language=None, provider=None):
        """
        Get the provider URL for a given language and provider name.

        Args:
            language: tuple (Audio, Subtitles). Defaults to the selected language pair.
            provider: str, provider name. Defaults to self.selected_provider.

        Returns:
            str URL if found, else None
        """
        if language is None:
            language = self.__get_language()
        if language is None:
            return None
        if provider is None:
            provider = self.selected_provider

        # Find matching key by comparing enum values instead of instances
        # This handles cases where enum instances might be different due to import/identity issues
        matching_key = None
        for key in self.provider_data._data.keys():
            if key[0].value == language[0].value and key[1].value == language[1].value:
                matching_key = key
                break

        # Use matching key if found, otherwise try direct lookup
        if matching_key:
            provider_dict = self.provider_data._data[matching_key]
        else:
            provider_dict = self.provider_data.get(language)
            if not provider_dict:
                return None

        return provider_dict.get(provider)

    def __get_language(self):
        """Map the currently selected UI language label (e.g. "German Dub") back
        to its LANG_KEY_MAP key, used to build redirect_url."""
        return LANG_KEY_MAP.get(INVERSE_LANG_LABELS.get(self.selected_language))

    # Episode actions are implemented in mediaforge.models.common.common
    download = episode_download
    watch = episode_watch
    syncplay = episode_syncplay

    # -----------------------------
    # Extraction helpers
    # -----------------------------

    # TODO: extract thumbnail lazy loaded too
    def __extract_provider_data(self):
        """
        Extract provider links grouped by (Audio, Subtitles).

        Returns:
            dict[(Audio, Subtitles)][provider_name]
        """

        """
        <ul class="row">
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink2738955" data-lang-key="1" data-link-id="2738955" data-link-target="/redirect/2738955" data-external-embed="false">
                <div class="generateInlinePlayer">
                    <a class="watchEpisode" itemprop="url" href="/redirect/2738955" target="_blank">
                        <i class="icon VOE" title="Hoster VOE"></i>
                        <h4>VOE</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink2892597" data-lang-key="1" data-link-id="2892597" data-link-target="/redirect/2892597" data-external-embed="false">
                <div>
                    <a class="watchEpisode" itemprop="url" href="/redirect/2892597" target="_blank">
                        <i class="icon Filemoon" title="Hoster Filemoon"></i>
                        <h4>Filemoon</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink3033759" data-lang-key="1" data-link-id="3033759" data-link-target="/redirect/3033759" data-external-embed="false">
                <div>
                    <a class="watchEpisode" itemprop="url" href="/redirect/3033759" target="_blank">
                        <i class="icon Vidmoly" title="Hoster Vidmoly"></i>
                        <h4>Vidmoly</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink2739118" data-lang-key="2" data-link-id="2739118" data-link-target="/redirect/2739118" data-external-embed="false" style="display: none;">
                <div class="generateInlinePlayer">
                    <a class="watchEpisode" itemprop="url" href="/redirect/2739118" target="_blank">
                        <i class="icon VOE" title="Hoster VOE"></i>
                        <h4>VOE</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink2892472" data-lang-key="2" data-link-id="2892472" data-link-target="/redirect/2892472" data-external-embed="false" style="display: none;">
                <div>
                    <a class="watchEpisode" itemprop="url" href="/redirect/2892472" target="_blank">
                        <i class="icon Filemoon" title="Hoster Filemoon"></i>
                        <h4>Filemoon</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink3682431" data-lang-key="2" data-link-id="3682431" data-link-target="/redirect/3682431" data-external-embed="false" style="display: none;">
                <div>
                    <a class="watchEpisode" itemprop="url" href="/redirect/3682431" target="_blank">
                        <i class="icon Vidmoly" title="Hoster Vidmoly"></i>
                        <h4>Vidmoly</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink2738802" data-lang-key="3" data-link-id="2738802" data-link-target="/redirect/2738802" data-external-embed="false" style="display: none;">
                <div class="generateInlinePlayer">
                    <a class="watchEpisode" itemprop="url" href="/redirect/2738802" target="_blank">
                        <i class="icon VOE" title="Hoster VOE"></i>
                        <h4>VOE</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink3595798" data-lang-key="3" data-link-id="3595798" data-link-target="/redirect/3595798" data-external-embed="false" style="display: none;">
                <div>
                    <a class="watchEpisode" itemprop="url" href="/redirect/3595798" target="_blank">
                        <i class="icon Filemoon" title="Hoster Filemoon"></i>
                        <h4>Filemoon</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
            <li class="col-md-3 col-xs-12 col-sm-6 episodeLink3682483" data-lang-key="3" data-link-id="3682483" data-link-target="/redirect/3682483" data-external-embed="false" style="display: none;">
                <div>
                    <a class="watchEpisode" itemprop="url" href="/redirect/3682483" target="_blank">
                        <i class="icon Vidmoly" title="Hoster Vidmoly"></i>
                        <h4>Vidmoly</h4>
                        <div class="hosterSiteVideoButton">Video öffnen</div>
                    </a>
                    <span>
                    </span>
                </div>
            </li>
        </ul>
        """

        result = defaultdict(dict)

        html = self._html
        if "data-play-url" in html:
            page = BeautifulSoup(html, "html.parser")
            for button in page.select(".hb-host-item[data-play-url][data-provider-name][data-language-id]"):
                language = LANG_KEY_MAP.get(button["data-language-id"])
                provider = button["data-provider-name"]
                path = button["data-play-url"]
                if language and provider and provider != "Anbieter" and path.startswith("/r?t="):
                    result[language][provider] = urljoin(self.url, path)
            if result:
                return dict(result)

        # Pattern to find <li data-lang-key="...">...</li>
        li_pattern = re.compile(
            r'<li\s+[^>]*data-lang-key="(?P<key>\d+)"[^>]*>(?P<content>.*?)</li>',
            re.DOTALL,
        )
        # Pattern to find <h4>Provider</h4>
        h4_pattern = re.compile(r"<h4>(.*?)</h4>", re.DOTALL)
        # Pattern to find <a class="watchEpisode" href="...">
        a_pattern = re.compile(
            r'<a\s+[^>]*class="watchEpisode"[^>]*href="([^"]+)"', re.DOTALL
        )

        for match in li_pattern.finditer(html):
            lang_key = match.group("key")
            if lang_key not in LANG_KEY_MAP:
                continue

            audio, subtitles = LANG_KEY_MAP[lang_key]
            content = match.group("content")

            # Extract provider name
            h4_match = h4_pattern.search(content)
            if not h4_match:
                continue
            provider = h4_match.group(1).strip()

            # Extract URL
            a_match = a_pattern.search(content)
            if not a_match:
                continue
            href = a_match.group(1)

            # Build absolute URL
            parsed_url = urlparse(self.url)
            domain = f"{parsed_url.scheme}://{parsed_url.netloc}"
            url = f"{domain}{href}"

            result[(audio, subtitles)][provider] = url

        return dict(result)

    def __extract_is_movie(self):
        """
        Determine whether the current URL points to a movie page.

        Returns:
            bool: True if the URL matches the movie pattern, otherwise False.
        """
        return self.url.rsplit("/", 2)[1] == "filme"

    def __extract_skip_times(self):
        """Fetch AniSkip op/ed intervals for this episode via the MAL id resolved
        from the parent series. Movies have no skip times (aniskip is
        season/episode-indexed only)."""
        if self.is_movie:
            return None

        from ...aniskip import get_skip_times

        mal_id = self.series.mal_id
        logger.debug(f"Fetching MAL IDs for series: {mal_id}")

        season_number = self.season.season_number - 1
        logger.debug(f"Using season number: {season_number + 1}")

        episode_number = self.episode_number
        logger.debug(f"Using episode number: {episode_number}")

        return get_skip_times(mal_id[season_number], episode_number)
