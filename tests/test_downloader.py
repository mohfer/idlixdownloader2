#!/usr/bin/env python3
"""
Comprehensive unit tests for idlixdownloader2
Tests core functionality with mocked dependencies
"""

import os
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch
from idlixdownloader2 import MajorPlayDownloader, tui
from idlixdownloader2.downloader import (
    DownloadCancelled,
    load_preferences,
    main as cli_main,
    parse_variants,
    pick_variant,
    save_preferences,
    tier_from_bandwidth,
    tier_of_height,
)
from idlixdownloader2.tui import (
    format_console_event,
    format_log_event,
    HomeScreen,
    ListModalScreen,
    LogPanel,
    SelectScreen,
)
from textual.app import App
from textual.widgets import Static


class TestConfigPlaylist(unittest.TestCase):
    """Test config playlist parsing"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()
        self.downloader.config_url = 'https://e2e.majorplay.net/config.json?t=token123'
        # Deterministic tests: no cross-session preferences on disk.
        patcher = patch(
            'idlixdownloader2.downloader.load_preferences', return_value={}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch('builtins.input')
    def test_parse_config_highest_resolution(self, mock_input):
        """Test selecting highest resolution (default)"""
        mock_input.return_value = ''

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
video-1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
video-720p.m3u8
#EXT-X-MEDIA:TYPE=AUDIO,URI="audio.m3u8"
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertIn('1080p', self.downloader.video_playlist_url)

    @patch('builtins.input')
    def test_parse_config_selected_resolution(self, mock_input):
        """Test selecting specific resolution"""
        mock_input.return_value = '2'

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
video-1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
video-720p.m3u8
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertIn('720p', self.downloader.video_playlist_url)

    @patch('builtins.input')
    def test_parse_config_invalid_choice_retries(self, mock_input):
        """Test invalid resolution choice triggers retry"""
        mock_input.side_effect = ['99', '1']

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
video-1080p.m3u8
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertEqual(mock_input.call_count, 2)

    @patch('builtins.input')
    def test_parse_config_non_numeric_retries(self, mock_input):
        """Test non-numeric input triggers retry"""
        mock_input.side_effect = ['abc', '1']

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
video-1080p.m3u8
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertEqual(mock_input.call_count, 2)

    def test_parse_config_no_variants(self):
        """Test error when no video variants found"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '#EXTM3U\n'

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            with self.assertRaises(Exception) as context:
                self.downloader.get_config_playlist()
            self.assertIn('No video variants', str(context.exception))

    def test_parse_config_url_not_set(self):
        """Test when config URL is not set"""
        self.downloader.config_url = None
        result = self.downloader.get_config_playlist()
        self.assertFalse(result)

    def test_resume_matches_by_tier_when_resolution_unknown(self):
        """Resume matches the saved tier, not a per-title bitrate"""
        self.downloader.resume_mode = True
        self.downloader.saved_quality = 1080

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=700000
video-low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3500000
video-mid.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5800000
video-high.m3u8
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertIn('video-high', self.downloader.video_playlist_url)
            self.assertEqual(self.downloader.selected_quality, 1080)

    def test_resume_falls_back_to_nearest_tier(self):
        """Picked 1080 but only 480+720 exist -> 720"""
        self.downloader.resume_mode = True
        self.downloader.saved_quality = 1080

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=700000,RESOLUTION=854x480
video-low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3500000,RESOLUTION=1280x720
video-mid.m3u8
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertIn('video-mid', self.downloader.video_playlist_url)

    def test_label_uses_name_when_resolution_missing(self):
        """Old-style masters carry NAME="720p" instead of RESOLUTION"""
        self.downloader.resume_mode = True
        self.downloader.saved_quality = 720

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=700000,NAME="360p"
video-360.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=3500000,NAME="720p"
video-720.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=5800000,NAME="1080p"
video-1080.m3u8
'''

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_config_playlist()
            self.assertTrue(result)
            self.assertIn('video-720', self.downloader.video_playlist_url)
            self.assertEqual(self.downloader.selected_quality_label, '720p')

    def test_legacy_state_without_quality_prompts(self):
        """Old state with only resolution=unknown cannot auto-match"""
        self.downloader.resume_mode = True
        self.downloader.saved_quality = None

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=700000
video-low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5800000
video-high.m3u8
'''

        with patch('builtins.input', return_value='') as mock_input:
            with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
                result = self.downloader.get_config_playlist()
                self.assertTrue(result)
                mock_input.assert_called()
                self.assertIn('video-high', self.downloader.video_playlist_url)


    def test_batch_reuses_preferred_tier(self):
        """Batch downloads should not re-prompt for quality"""
        self.downloader.batch_mode = True
        self.downloader.preferred_quality = 720

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
video-1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
video-720p.m3u8
'''

        with patch.object(
            self.downloader.scraper, 'get', return_value=mock_response
        ), patch('builtins.input') as mock_input:
            result = self.downloader.get_config_playlist()

        self.assertTrue(result)
        self.assertIn('720p', self.downloader.video_playlist_url)
        mock_input.assert_not_called()

    def test_stored_preference_becomes_default_quality(self):
        """A saved tier is highlighted as the default in the prompt"""
        with patch(
            'idlixdownloader2.downloader.load_preferences',
            return_value={'quality': 720},
        ), patch('builtins.input', return_value='') as mock_input:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.text = '''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
video-1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
video-720p.m3u8
'''
            with patch.object(
                self.downloader.scraper, 'get', return_value=mock_response
            ):
                result = self.downloader.get_config_playlist()

        self.assertTrue(result)
        self.assertIn('720p', self.downloader.video_playlist_url)
        mock_input.assert_called_once()


class TestVideoInfo(unittest.TestCase):
    """Test video info extraction"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_extract_title(self):
        """Test title extraction from meta tag"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '<div data-postid="12345">Content</div><meta itemprop="name" content="Test Movie">'

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_video_info('https://z4.idlixku.com/movie/test')
            self.assertTrue(result)
            self.assertEqual(self.downloader.video_name, 'Test Movie')

    def test_fallback_to_url_slug(self):
        """Test fallback to URL slug when title not found"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '<html><body>No meta tag</body></html>'

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            result = self.downloader.get_video_info('https://z4.idlixku.com/movie/toy-story-5')
            self.assertTrue(result)
            self.assertEqual(self.downloader.video_name, 'toy-story-5')

    def test_http_error(self):
        """Test HTTP error handling"""
        mock_response = Mock()
        mock_response.status_code = 404

        with patch.object(self.downloader.scraper, 'get', return_value=mock_response):
            with self.assertRaises(Exception) as context:
                self.downloader.get_video_info('https://z4.idlixku.com/movie/test')
            self.assertIn('Failed to fetch page', str(context.exception))


class TestHttpGetRetry(unittest.TestCase):
    """Test the retry wrapper used for playlist/init/segment requests"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_retries_after_connection_reset(self):
        """A transient reset should be retried instead of aborting"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = "ok"

        with patch.object(
            self.downloader.scraper,
            'get',
            side_effect=[ConnectionResetError(10054, 'reset'), mock_response],
        ), patch('idlixdownloader2.downloader.time.sleep'):
            response = self.downloader._http_get('https://cdn.example/playlist.json')

        self.assertEqual(response.status_code, 200)

    def test_retries_transient_server_error(self):
        """5xx responses should be retried"""
        error_response = Mock()
        error_response.status_code = 503
        ok_response = Mock()
        ok_response.status_code = 200

        with patch.object(
            self.downloader.scraper,
            'get',
            side_effect=[error_response, ok_response],
        ), patch('idlixdownloader2.downloader.time.sleep'):
            response = self.downloader._http_get('https://cdn.example/playlist.json')

        self.assertEqual(response.status_code, 200)

    def test_raises_after_exhausting_retries(self):
        """Persistent failures should surface after the retry budget"""
        with patch.object(
            self.downloader.scraper,
            'get',
            side_effect=ConnectionResetError(10054, 'reset'),
        ) as mock_get, patch('idlixdownloader2.downloader.time.sleep'):
            with self.assertRaises(ConnectionResetError):
                self.downloader._http_get('https://cdn.example/playlist.json', retries=3)

        self.assertEqual(mock_get.call_count, 3)


class TestSegmentUrls(unittest.TestCase):
    """Test JWT propagation to playlist, init, and segment URLs"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_absolute_init_url_gets_jwt_token(self):
        """Absolute EXT-X-MAP URLs must carry the playlist token"""
        playlist_url = (
            "https://e2e.majorplay.net/v/z5/id/p/vid/data-1.json"
            "?t=TOKEN&pm=browser"
        )
        playlist_text = "\n".join([
            "#EXTM3U",
            '#EXT-X-MAP:URI="https://g5.cdn.example/v/z5/id/p/vid/cdn/cover.jpg"',
            "#EXTINF:6.0,",
            "https://g5.cdn.example/v/z5/id/p/vid/cdn/chunk-1.js",
        ])
        requested = []

        def fake_get(url, **kwargs):
            requested.append(url)
            response = Mock()
            response.status_code = 200
            response.content = b"data"
            response.text = playlist_text if "data-1.json" in url else ""
            return response

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(self.downloader, "_http_get", side_effect=fake_get):
                self.downloader.download_segments(playlist_url, f"{tmp}/video")

        init_requests = [u for u in requested if "cover.jpg" in u]
        self.assertEqual(len(init_requests), 1)
        self.assertIn("t=TOKEN", init_requests[0])


class TestOutputPaths(unittest.TestCase):
    """Test the year-based output layout"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_movie_with_year(self):
        with patch.dict(os.environ, {}, clear=True):
            paths = MajorPlayDownloader.output_paths("Toy Story 5", 2026)
        self.assertEqual(paths['output'], "output/Toy Story 5 (2026).mkv")
        self.assertEqual(paths['segments_dir'], "output/.segments/Toy Story 5 (2026)")
        self.assertEqual(paths['state_file'], "output/.state/Toy Story 5 (2026).json")

    def test_movie_without_year(self):
        with patch.dict(os.environ, {}, clear=True):
            paths = MajorPlayDownloader.output_paths("Old Movie", None)
        self.assertEqual(paths['output'], "output/Old Movie.mkv")

    def test_custom_output_dirs_from_env(self):
        env = {
            'IDLIXDOWNLOADER_MOVIE_DIR': '/opt/data/Movie',
            'IDLIXDOWNLOADER_SERIES_DIR': '/opt/data/TV Series',
        }
        with patch.dict(os.environ, env):
            movie = MajorPlayDownloader.output_paths("Dune", 2021)
            series = MajorPlayDownloader.output_paths("Berlin", 2023, 1, 1)
        self.assertEqual(movie['output'], "/opt/data/Movie/Dune (2021).mkv")
        self.assertEqual(
            movie['state_file'], "/opt/data/Movie/.state/Dune (2021).json"
        )
        self.assertEqual(
            series['output'],
            "/opt/data/TV Series/Berlin (2023)/Season 01/Berlin - s01e01.mkv",
        )

    def test_series_episode_layout(self):
        with patch.dict(os.environ, {}, clear=True):
            paths = MajorPlayDownloader.output_paths("Berlin", 2023, 1, 1)
        self.assertEqual(
            paths['output'],
            "output/Berlin (2023)/Season 01/Berlin - s01e01.mkv",
        )
        self.assertEqual(
            paths['segments_dir'],
            "output/Berlin (2023)/Season 01/.segments/s01e01",
        )
        self.assertEqual(
            paths['state_file'],
            "output/Berlin (2023)/Season 01/.state/s01e01.json",
        )

    def test_unsafe_characters_sanitized(self):
        with patch.dict(os.environ, {}, clear=True):
            paths = MajorPlayDownloader.output_paths('Re: Zero/Part 1?', None, 2, 10)
        self.assertIn('Re- Zero-Part 1-', paths['output'])
        self.assertEqual(
            paths['output'],
            "output/Re- Zero-Part 1-/Season 02/Re- Zero-Part 1- - s02e10.mkv",
        )


class TestStateSystem(unittest.TestCase):
    """Test download state save/load for resume capability"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_save_creates_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "deep", "nested", "state.json")
            self.downloader.save_state(state_file, "1920x1080", None)
            self.assertTrue(os.path.exists(state_file))

    def test_load_missing_state(self):
        result = self.downloader.load_state("does/not/exist.json")
        self.assertIsNone(result)

    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "state.json")
            subtitle_info = {
                'url': 'https://example.com/subtitle.vtt',
                'name': 'English',
                'language': 'eng',
            }
            self.downloader.save_state(
                state_file, "1920x1080", subtitle_info,
                bandwidth=5000000, label="Test Movie",
            )
            loaded = self.downloader.load_state(state_file)

        self.assertIsNotNone(loaded)
        self.assertEqual(loaded['label'], "Test Movie")
        self.assertEqual(loaded['resolution'], "1920x1080")
        self.assertEqual(loaded['bandwidth'], 5000000)
        self.assertEqual(loaded['subtitle']['language'], 'eng')


class TestLegacyState(unittest.TestCase):
    """Old flat-layout state is still discoverable for resume"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_find_legacy_movie_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            original_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                os.makedirs("output/Test Movie")
                with open("output/Test Movie/download_state.json", 'w') as f:
                    f.write('{"resolution": "1920x1080", "bandwidth": 5000000}')

                found = self.downloader.find_legacy_state("Test Movie")
            finally:
                os.chdir(original_cwd)

        self.assertIsNotNone(found)
        self.assertEqual(found[0], "Test Movie")
        self.assertEqual(found[1]['bandwidth'], 5000000)

    def test_find_legacy_episode_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            original_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                dirname = "output/Test Series S01E02 - Pilot"
                os.makedirs(dirname)
                with open(f"{dirname}/download_state.json", 'w') as f:
                    f.write('{"resolution": "1280x720"}')

                found = self.downloader.find_legacy_state(
                    "Test Series", season=1, episode=2
                )
            finally:
                os.chdir(original_cwd)

        self.assertIsNotNone(found)
        self.assertEqual(found[0], "Test Series S01E02 - Pilot")

    def test_no_legacy_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            original_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                result = self.downloader.find_legacy_state("Nothing Here")
            finally:
                os.chdir(original_cwd)
        self.assertIsNone(result)


class TestPreferences(unittest.TestCase):
    """Cross-session quality/subtitle preferences"""

    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {'IDLIXDOWNLOADER_CONFIG_DIR': tmpdir}
            with patch.dict(os.environ, env):
                save_preferences(bandwidth=2500000, subtitle='eng')
                prefs = load_preferences()

        self.assertEqual(prefs['bandwidth'], 2500000)
        self.assertEqual(prefs['subtitle'], 'eng')

    def test_save_merges_existing_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {'IDLIXDOWNLOADER_CONFIG_DIR': tmpdir}
            with patch.dict(os.environ, env):
                save_preferences(bandwidth=2500000)
                save_preferences(subtitle='ind')
                prefs = load_preferences()

        self.assertEqual(prefs['bandwidth'], 2500000)
        self.assertEqual(prefs['subtitle'], 'ind')

    def test_load_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {'IDLIXDOWNLOADER_CONFIG_DIR': tmpdir}
            with patch.dict(os.environ, env):
                self.assertEqual(load_preferences(), {})


class TestDownloadedMarkers(unittest.TestCase):
    """Episode list labels carry a check mark for finished downloads"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()
        self.episodes = [
            {'episodeNumber': 1, 'name': 'One'},
            {'episodeNumber': 2, 'name': 'Two'},
        ]

    def test_label_marks_downloaded_episode(self):
        labels = MajorPlayDownloader._episode_labels(self.episodes, downloaded={1})
        self.assertTrue(labels[0].startswith("✔"))
        self.assertFalse(labels[1].startswith("✔"))
        self.assertIn("E01", labels[0])

    def test_no_markers_without_downloaded(self):
        labels = MajorPlayDownloader._episode_labels(self.episodes)
        self.assertFalse(labels[0].startswith("✔"))

    def test_is_episode_downloaded_checks_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            original_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                self.assertFalse(
                    self.downloader.is_episode_downloaded("Berlin", 2023, 1, 1)
                )
                paths = MajorPlayDownloader.output_paths("Berlin", 2023, 1, 1)
                os.makedirs(os.path.dirname(paths['output']))
                with open(paths['output'], 'w') as f:
                    f.write('x')
                self.assertTrue(
                    self.downloader.is_episode_downloaded("Berlin", 2023, 1, 1)
                )
            finally:
                os.chdir(original_cwd)


class TestLanguageParsing(unittest.TestCase):
    """Test language extraction from subtitle URLs"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_parse_language_indonesian(self):
        """Test parsing Indonesian language code from URL"""
        url = "https://e2e.majorplay.net/v/z5/abc/i18n/id/subtitle.vtt?t=token"
        result = self.downloader.get_language_from_subtitle_url(url)
        self.assertEqual(result, "Indonesian")

    def test_parse_language_english(self):
        """Test parsing English language code from URL"""
        url = "https://e2e.majorplay.net/v/z5/abc/i18n/en/subtitle.vtt?t=token"
        result = self.downloader.get_language_from_subtitle_url(url)
        self.assertEqual(result, "English")

    def test_parse_language_unknown_code(self):
        """Test parsing unknown language code returns uppercase code"""
        url = "https://e2e.majorplay.net/v/z5/abc/i18n/xx/subtitle.vtt?t=token"
        result = self.downloader.get_language_from_subtitle_url(url)
        self.assertEqual(result, "XX")

    def test_parse_language_no_pattern(self):
        """Test URL without language pattern returns None"""
        url = "https://example.com/subtitle.vtt"
        result = self.downloader.get_language_from_subtitle_url(url)
        self.assertIsNone(result)

    def test_format_playlist_name_and_language(self):
        label = self.downloader.format_subtitle_label({
            'name': 'Bahasa Indonesia',
            'language': 'id',
            'url': 'https://e2e.majorplay.net/subs.vtt',
        })
        self.assertEqual(label, 'Bahasa Indonesia (Indonesian)')

    def test_format_hash_with_i18n_url(self):
        label = self.downloader.format_subtitle_label({
            'name': 'd0690e6eec95a54d285545da878c41af',
            'language': None,
            'url': 'https://e2e.majorplay.net/v/x/i18n/en/subtitle.vtt?t=tok',
        })
        self.assertEqual(label, 'English Subtitle')

    def test_format_hash_without_language(self):
        label = self.downloader.format_subtitle_label({
            'name': 'd0690e6eec95a54d285545da878c41af',
            'language': None,
            'url': 'https://e2e.majorplay.net/subs-legacy/d0690e6eec95a54d285545da878c41af.vtt',
        })
        self.assertEqual(label, 'Subtitle')

    def test_format_hash_without_language_indexed(self):
        label = self.downloader.format_subtitle_label({
            'name': 'd0690e6eec95a54d285545da878c41af',
            'language': None,
            'url': 'https://e2e.majorplay.net/subs-legacy/hash.vtt',
        }, index=2)
        self.assertEqual(label, 'Subtitle 2')

    def test_format_none_subtitle(self):
        self.assertEqual(self.downloader.format_subtitle_label(None), 'none')

    def test_normalize_language_aliases(self):
        """Codes, names, and regional variants map to canonical tags"""
        for value in ('en', 'eng', 'English', 'en-US', 'English (US)'):
            self.assertEqual(
                self.downloader.normalize_language(value), ('eng', 'English')
            )
        for value in ('id', 'ind', 'in', 'Indonesian', 'Bahasa Indonesia'):
            self.assertEqual(
                self.downloader.normalize_language(value), ('ind', 'Indonesian')
            )
        self.assertEqual(self.downloader.normalize_language('xx'), (None, None))

    def test_resolve_language_prefers_i18n_url(self):
        """The canonical URL path wins over a conflicting API language"""
        code, name = self.downloader.resolve_subtitle_language({
            'name': 'English',
            'language': 'id',
            'url': 'https://e2e.majorplay.net/v/x/i18n/en/subtitle.vtt',
        })
        self.assertEqual((code, name), ('eng', 'English'))

    def test_resolve_language_falls_back_to_api(self):
        """API metadata is used when the URL has no /i18n/ path"""
        code, name = self.downloader.resolve_subtitle_language({
            'name': 'Bahasa Indonesia',
            'language': 'id',
            'url': 'https://e2e.majorplay.net/subs.vtt',
        })
        self.assertEqual((code, name), ('ind', 'Indonesian'))

    def test_build_mux_command_uses_detected_language(self):
        """The MKV subtitle track must not be hardcoded to Indonesian"""
        cmd = self.downloader.build_mux_command(
            'video.mp4',
            'output.mkv',
            audio_complete='audio.mp4',
            subtitle_file='subtitle.vtt',
            subtitle_language='eng',
            subtitle_language_name='English',
        )
        self.assertIn('language=eng', cmd)
        self.assertIn('title=English', cmd)
        self.assertNotIn('language=ind', cmd)

    def test_build_mux_command_unknown_language(self):
        """Unknown languages are tagged und instead of guessed"""
        cmd = self.downloader.build_mux_command(
            'video.mp4',
            'output.mkv',
            subtitle_file='subtitle.vtt',
        )
        self.assertIn('language=und', cmd)


class FakeUI:
    """Scripted UI for series-selection flow tests."""

    def __init__(self, seasons=None, episodes=None):
        self.seasons_results = list(seasons or [])
        self.episodes_results = list(episodes or [])
        self.log_events = []
        self.season_calls = []
        self.episode_calls = []

    def log_event(self, level, message):
        self.log_events.append((level, message))

    def log(self, message):
        self.log_event('info', message)

    def set_info(self, **fields):
        pass

    def select_seasons(self, title, labels, preselected=None):
        self.season_calls.append(preselected)
        return self.seasons_results.pop(0)

    def select_episodes(self, title, labels, season, header=None):
        self.episode_calls.append((season, header))
        return self.episodes_results.pop(0)


class TestSeriesSelection(unittest.TestCase):
    """Interactive season/episode selection for parent series URLs"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()
        self.ui = FakeUI()
        self.downloader.ui = self.ui
        self.url = "https://z4.idlixku.com/series/the-pitt-2025"
        self.seasons = [
            {'seasonNumber': 1, 'episodeCount': 2, 'isPublished': True},
            {'seasonNumber': 2, 'episodeCount': 2, 'isPublished': True},
        ]
        self.episodes = [
            {'episodeNumber': 1, 'name': '7:00 A.M.', 'hasVideo': True, 'runtime': 53},
            {'episodeNumber': 2, 'name': '8:00 A.M.', 'hasVideo': True, 'runtime': 51},
        ]

    def _patch_resolver(self):
        return (
            patch.object(
                self.downloader.resolver, 'list_seasons',
                return_value=('The Pitt', self.seasons),
            ),
            patch.object(
                self.downloader.resolver, 'list_episodes',
                return_value=self.episodes,
            ),
        )

    def _run(self, seasons_results, episodes_results=()):
        for result in seasons_results:
            self.ui.seasons_results.append(result)
        for result in episodes_results:
            self.ui.episodes_results.append(result)
        season_patch, episode_patch = self._patch_resolver()
        with season_patch, episode_patch:
            return self.downloader.prepare_series_targets(self.url)

    def test_whole_season_confirm_downloads_all_episodes(self):
        """Space a season then Enter downloads every episode of it"""
        targets = self._run(seasons_results=[("confirm", [1])])
        self.assertEqual(
            targets,
            [
                (f"{self.url}/season/2/episode/1", 2, 1),
                (f"{self.url}/season/2/episode/2", 2, 2),
            ],
        )

    def test_enter_on_unselected_season_drills_into_episodes(self):
        """Enter without selection opens the season's episode list"""
        targets = self._run(
            seasons_results=[("drill", {"index": 0, "selected": []})],
            episodes_results=[[1]],  # episode index 1 → E02
        )
        self.assertEqual(
            targets,
            [(f"{self.url}/season/1/episode/2", 1, 2)],
        )

    def test_drill_back_returns_to_season_menu(self):
        """Esc in the episode menu goes back, keeping pending selection"""
        targets = self._run(
            seasons_results=[
                ("drill", {"index": 0, "selected": []}),
                ("confirm", [0]),
            ],
            episodes_results=[None],  # Esc in episode menu
        )
        self.assertEqual(
            targets,
            [
                (f"{self.url}/season/1/episode/1", 1, 1),
                (f"{self.url}/season/1/episode/2", 1, 2),
            ],
        )
        # Season menu shown twice; the second call keeps pending selection.
        self.assertEqual(len(self.ui.season_calls), 2)

    def test_drill_merges_pending_whole_season(self):
        """A drilled season's picks merge with previously spaced seasons"""
        targets = self._run(
            seasons_results=[("drill", {"index": 0, "selected": [1]})],
            episodes_results=[[0]],  # S01E01
        )
        self.assertEqual(
            targets,
            [
                (f"{self.url}/season/1/episode/1", 1, 1),
                (f"{self.url}/season/2/episode/1", 2, 1),
                (f"{self.url}/season/2/episode/2", 2, 2),
            ],
        )

    def test_back_from_season_menu_returns_none(self):
        targets = self._run(seasons_results=[("back", None)])
        self.assertIsNone(targets)

    def test_specific_episode_url_is_unchanged(self):
        url = f"{self.url}/season/1/episode/2"
        self.assertEqual(
            self.downloader.prepare_series_targets(url),
            [(url, 1, 2)],
        )

    def test_explicit_season_episode_overrides_url(self):
        url = f"{self.url}/season/1/episode/1"
        targets = self.downloader.prepare_series_targets(
            url, season=2, episode=3
        )
        self.assertEqual(
            targets,
            [(f"{self.url}/season/2/episode/3", 2, 3)],
        )

    def test_movie_url_is_unchanged(self):
        url = "https://z4.idlixku.com/movie/toy-story-5-2026"
        self.assertEqual(
            self.downloader.prepare_series_targets(url),
            [(url, None, None)],
        )

    def test_explicit_season_without_episode_shows_episode_menu(self):
        url = f"{self.url}/season/1"
        self.ui.episodes_results = [[0, 1]]
        season_patch, episode_patch = self._patch_resolver()
        with season_patch, episode_patch:
            targets = self.downloader.prepare_series_targets(url, season=1)
        self.assertEqual(
            targets,
            [
                (f"{self.url}/season/1/episode/1", 1, 1),
                (f"{self.url}/season/1/episode/2", 1, 2),
            ],
        )


class TestTuiFallback(unittest.TestCase):
    """TUI must still work when stdin is piped (tests, scripts)"""

    def test_numbered_select(self):
        with patch('builtins.input', return_value='2'):
            self.assertEqual(tui.select('Title', ['a', 'b'], 'sub'), 1)

    def test_numbered_select_default(self):
        with patch('builtins.input', return_value=''):
            self.assertEqual(tui.select('Title', ['a', 'b'], default=1), 1)

    def test_text_prompt_default(self):
        with patch('builtins.input', return_value=''):
            self.assertEqual(tui.prompt_text('Title', default='x'), 'x')

    def test_confirm_accepts_yn_when_piped(self):
        with patch('builtins.input', return_value='n'):
            self.assertFalse(tui.confirm('Include?', default=True))
        with patch('builtins.input', return_value=''):
            self.assertTrue(tui.confirm('Include?', default=True))

    def test_cli_opens_tui_when_url_omitted(self):
        with patch('idlixdownloader2.tui.is_interactive', return_value=True), \
                patch(
                    'idlixdownloader2.tui.run_app', return_value=0
                ) as run_app:
            self.assertEqual(cli_main([]), 0)

        run_app.assert_called_once()
        self.assertIsNone(run_app.call_args[0][0])

    def test_cli_passes_url_to_tui(self):
        url = 'https://z4.idlixku.com/movie/x'
        with patch('idlixdownloader2.tui.is_interactive', return_value=True), \
                patch(
                    'idlixdownloader2.tui.run_app', return_value=0
                ) as run_app:
            self.assertEqual(cli_main([url]), 0)

        self.assertEqual(run_app.call_args[0][0], url)


class TestTuiPageUrl(unittest.TestCase):
    def test_series_result(self):
        self.assertEqual(
            tui.DownloaderApp._page_url(
                {"slug": "the-pitt-2025", "contentType": "tv_series"}
            ),
            "https://z4.idlixku.com/series/the-pitt-2025",
        )

    def test_movie_result(self):
        self.assertEqual(
            tui.DownloaderApp._page_url(
                {"slug": "toy-story-5-2026", "contentType": "movie"}
            ),
            "https://z4.idlixku.com/movie/toy-story-5-2026",
        )

    def test_missing_slug(self):
        self.assertIsNone(tui.DownloaderApp._page_url({"contentType": "movie"}))


class TestLogFormatting(unittest.TestCase):
    """Structured log events render per-target (TUI badges / console ASCII)"""

    def test_tui_badges_per_level(self):
        cases = {
            "step": "▸ pesan",
            "info": "· pesan",
            "ok": "✔ pesan",
            "warn": "⚠ pesan",
            "error": "✖ pesan",
            "debug": "· pesan",
        }
        for level, expected in cases.items():
            text = format_log_event(level, "pesan")
            self.assertEqual(text.plain, expected)

    def test_tui_unknown_level_defaults_to_info(self):
        text = format_log_event("mystery", "pesan")
        self.assertEqual(text.plain, "· pesan")

    def test_tui_multiline_message_indented(self):
        text = format_log_event("error", "baris 1\nbaris 2")
        self.assertEqual(text.plain, "✖ baris 1\n  baris 2")

    def test_console_markers_per_level(self):
        self.assertEqual(format_console_event("ok", "done"), "[OK] done")
        self.assertEqual(format_console_event("warn", "awas"), "[!] awas")
        self.assertEqual(format_console_event("error", "rusak"), "[X] rusak")
        self.assertEqual(format_console_event("debug", "detil"), "[DEBUG] detil")
        self.assertEqual(format_console_event("info", "catatan"), "catatan")
        self.assertEqual(
            format_console_event("step", "[1/6] mulai"), "\n[1/6] mulai"
        )


class TestLogPanel(unittest.IsolatedAsyncioTestCase):
    """LogPanel buffers events and toggles debug visibility"""

    class _App(App):
        def compose(self):
            yield LogPanel()

    async def test_debug_hidden_by_default_and_toggles(self):
        async with self._App().run_test() as pilot:
            panel = pilot.app.query_one(LogPanel)
            panel.log_event("info", "terlihat")
            panel.log_event("debug", "tersembunyi")
            panel.log_event("ok", "also visible")

            self.assertEqual(panel.events, [
                ("info", "terlihat"),
                ("debug", "tersembunyi"),
                ("ok", "also visible"),
            ])

            panel.toggle_debug()
            self.assertTrue(panel.show_debug)
            panel.toggle_debug()
            self.assertFalse(panel.show_debug)


class TestCancelAndRetry(unittest.TestCase):
    """Cancellation and the extra retry pass for failed segments"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_cancel_requested_raises_immediately(self):
        self.downloader.request_cancel()
        with self.assertRaises(DownloadCancelled):
            self.downloader.download_segments(
                "https://cdn.example/playlist.json", "unused"
            )

    def test_failed_segments_retried_then_summarized(self):
        playlist = Mock()
        playlist.status_code = 200
        playlist.text = "#EXTM3U\nseg-1.js\nseg-2.js\n"
        bad = Mock()
        bad.status_code = 500

        with patch.object(
            self.downloader,
            "_http_get",
            side_effect=[playlist, bad, bad, bad, bad],
        ):
            with self.assertRaises(Exception) as ctx:
                self.downloader.download_segments(
                    "https://cdn.example/playlist.json", "unused"
                )

        message = str(ctx.exception)
        self.assertIn("segments failed", message)
        self.assertIn("[1, 2]", message)

    def test_cancel_during_download_raises(self):
        playlist = Mock()
        playlist.status_code = 200
        playlist.text = "#EXTM3U\nseg-1.js\n"
        ok = Mock()
        ok.status_code = 200
        ok.content = b"data"

        self.downloader.request_cancel()
        with patch.object(
            self.downloader,
            "_http_get",
            side_effect=[playlist, ok],
        ):
            with self.assertRaises(DownloadCancelled):
                self.downloader.download_segments(
                    "https://cdn.example/playlist.json", "unused"
                )

    def test_successful_segments_after_retry_pass(self):
        playlist = Mock()
        playlist.status_code = 200
        playlist.text = "#EXTM3U\nseg-1.js\n"
        bad = Mock()
        bad.status_code = 500
        good = Mock()
        good.status_code = 200
        good.content = b"data"

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(
                self.downloader,
                "_http_get",
                side_effect=[playlist, bad, good],
            ):
                result = self.downloader.download_segments(
                    "https://cdn.example/playlist.json",
                    os.path.join(tmpdir, "video"),
                )
            self.assertEqual(len(result['segments']), 1)
            self.assertTrue(os.path.exists(result['segments'][0]))

    def test_expired_jwt_renews_config_and_retries_segment(self):
        """A 401 segment triggers a claim refresh and is retried with new URLs"""
        playlist = Mock()
        playlist.status_code = 200
        playlist.text = "#EXTM3U\nseg-1.js\n"
        expired = Mock()
        expired.status_code = 401
        ok = Mock()
        ok.status_code = 200
        ok.content = b"data"

        def fake_http_get(url, **kwargs):
            if "playlist.json" in url:
                return playlist
            if self.downloader.renewed and url.endswith("seg-1.js?t=new"):
                return ok
            return expired

        self.downloader.renewed = False

        def fake_renew():
            self.downloader.renewed = True
            self.downloader.video_playlist_url = "https://cdn.example/fresh/playlist.json?t=new"
            return True

        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            self.downloader, "_http_get", side_effect=fake_http_get
        ), patch.object(self.downloader, "_renew_playback", side_effect=fake_renew):
            result = self.downloader.download_segments(
                "https://cdn.example/playlist.json?t=old",
                os.path.join(tmpdir, "video"),
            )

        self.assertEqual(len(result['segments']), 1)
        self.assertTrue(self.downloader.renewed)


class TestQualityTiers(unittest.TestCase):
    """Real stream heights are bucketed into the player's 480/720/1080 tiers"""

    def test_height_buckets(self):
        for height, tier in [
            (360, 480), (534, 480), (600, 720), (692, 720),
            (800, 720), (900, 1080), (1038, 1080), (1080, 1080),
        ]:
            self.assertEqual(tier_of_height(height), tier, height)

    def test_nearest_tier_prefers_higher_on_tie(self):
        variants = [
            {'tier': 480, 'bandwidth': 700000, 'height': 360, 'label': '480p'},
            {'tier': 720, 'bandwidth': 3500000, 'height': 720, 'label': '720p'},
        ]
        self.assertEqual(pick_variant(variants, 1080)['tier'], 720)
        self.assertEqual(pick_variant(variants, 480)['tier'], 480)

    def test_bandwidth_is_last_resort(self):
        self.assertEqual(tier_from_bandwidth(700000), 480)
        self.assertEqual(tier_from_bandwidth(3500000), 720)
        self.assertEqual(tier_from_bandwidth(5800000), 1080)

    def test_parse_variants_prefers_resolution_over_name(self):
        master = (
            '#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=900000,NAME="534p"\n'
            'data-a.json\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=854x480\n'
            'data-b.json\n'
        )
        variants = parse_variants(master)
        self.assertEqual([v['label'] for v in variants], ['480p', '480p'])
        self.assertEqual(variants[0]['url'], 'data-a.json')
        self.assertEqual(variants[1]['url'], 'data-b.json')


class TestItemLabels(unittest.TestCase):
    """Home/search labels split into aligned columns"""

    def test_parts_movie_and_series(self):
        movie = {
            "title": "Avengers: Endgame",
            "contentType": "movie",
            "releaseDate": "2019-04-24",
            "voteAverage": "8.25",
        }
        series = {
            "title": "The Pitt",
            "contentType": "tv_series",
            "firstAirDate": "2025-01-09",
        }
        self.assertEqual(
            tui.item_parts(movie),
            ("Avengers: Endgame", "Movie", "2019", "8.25"),
        )
        self.assertEqual(
            tui.item_parts(series), ("The Pitt", "Series", "2025", "")
        )

    def test_plain_label_joins_cells(self):
        label = tui.format_item_label(("Foo", "Movie", "2024", "8.0"))
        self.assertEqual(label, "Foo  |  Movie  |  2024  |  8.0")

    def test_aligned_labels_pad_columns(self):
        items = [
            {
                "title": "Avengers: Endgame",
                "contentType": "movie",
                "releaseDate": "2019-04-24",
                "voteAverage": "8.25",
            },
            {
                "title": "Verity",
                "contentType": "tv_series",
                "firstAirDate": "2026-01-01",
            },
        ]
        labels = tui.aligned_item_labels(items)
        # The first separator lands at the same column on every row.
        title_width = max(len("Avengers: Endgame"), len("Verity"))
        self.assertEqual(
            [label.index("  |  ") for label in labels],
            [title_width, title_width],
        )
        # Year column also aligns (rjust), rating last.
        self.assertTrue(labels[0].endswith("2019  |  8.25"))
        self.assertTrue(labels[1].endswith("2026"))

    def test_aligned_labels_empty_list(self):
        self.assertEqual(tui.aligned_item_labels([]), [])


class TestItemTables(unittest.TestCase):
    """Home/search and episode tables share aligned columns with a header"""

    ITEMS = [
        {
            "title": "Avengers: Endgame",
            "contentType": "movie",
            "releaseDate": "2019-04-24",
            "voteAverage": "8.25",
        },
        {
            "title": "Verity",
            "contentType": "tv_series",
            "firstAirDate": "2026-01-01",
        },
    ]

    def test_item_table_header_aligns_with_rows(self):
        header, labels = tui.item_table(self.ITEMS)
        self.assertTrue(header.startswith("Title"))
        self.assertIn("Type", header)
        self.assertIn("Year", header)
        self.assertIn("Rating", header)
        # Header columns line up with the data rows.
        self.assertEqual(
            header.index("  |  "), labels[0].index("  |  ")
        )
        self.assertEqual(
            header.index("Year"), labels[0].index("2019")
        )

    def test_item_table_empty(self):
        self.assertEqual(tui.item_table([]), (None, []))

    def test_episode_table_header_and_check_column(self):
        episodes = [
            {"episodeNumber": 1, "name": "One", "runtime": 55},
            {"episodeNumber": 2, "name": "A Much Longer Name", "runtime": 9},
        ]
        header, labels = tui.episode_table(episodes, downloaded={1})
        # Header columns: Ep, Title, Runtime.
        self.assertIn("Ep", header)
        self.assertIn("Title", header)
        self.assertIn("Runtime", header)
        # Check column: ✔ for downloaded, blank otherwise, same width.
        self.assertTrue(labels[0].startswith("✔"))
        self.assertTrue(labels[1].startswith("  "))
        # Episode code and name columns line up across rows.
        self.assertEqual(
            labels[0].index("  E"), labels[1].index("  E")
        )
        # Runtime is right-aligned inside its column.
        self.assertTrue(labels[0].rstrip().endswith("55 min"))
        self.assertTrue(labels[1].rstrip().endswith("  9 min"))

    def test_episode_table_without_runtime_and_download(self):
        episodes = [{"episodeNumber": 3, "name": "Pilot"}]
        header, labels = tui.episode_table(episodes)
        self.assertNotIn("Runtime", header)
        self.assertEqual(labels, ["   E03  Pilot"])

    def test_episode_table_skips_numberless_episodes(self):
        header, labels = tui.episode_table([{"name": "Special"}])
        self.assertIsNone(header)
        self.assertEqual(labels, [])


class TestSelectScreenHeader(unittest.IsolatedAsyncioTestCase):
    """The SelectScreen header lines up with the toggle button column"""

    async def test_header_is_padded_for_toggle_button(self):
        app = App()
        async with app.run_test() as pilot:
            await app.push_screen(
                SelectScreen("Test", ["a", "b"], header="Ep  Title")
            )
            await pilot.pause()
            header_static = app.screen.query_one("#choices-header", Static)
            content = str(header_static.render())
            self.assertTrue(
                content.startswith("    "),
                f"header must start with the 4-char toggle pad: {content!r}",
            )


class TestListModalScreen(unittest.IsolatedAsyncioTestCase):
    """Choice menus are centered modals that return the chosen index"""

    class _App(App):
        CSS = tui.APP_CSS

    async def test_returns_selected_index_and_overlays(self):
        app = self._App()
        results = []
        async with app.run_test(size=(100, 30)) as pilot:
            underlying = app.screen
            await app.push_screen(
                ListModalScreen(
                    "Select quality", ["720p", "1080p"], "Video quality", 1
                ),
                results.append,
            )
            await pilot.pause()
            self.assertIsInstance(app.screen, ListModalScreen)
            # Overlay, not replacement: the previous screen stays in the stack.
            self.assertIn(underlying, app.screen_stack)
            # Centered, not stretched to the full screen.
            box = app.screen.query_one("#list-modal-box")
            self.assertGreater(box.region.x, 0)
            self.assertLess(box.region.right, app.size.width)
            # Default index 1 is highlighted; Enter dismisses with it.
            await pilot.press("enter")
            await pilot.pause()
        self.assertEqual(results, [1])

    async def test_escape_returns_none(self):
        app = self._App()
        results = []
        async with app.run_test() as pilot:
            await app.push_screen(
                ListModalScreen("Select subtitle", ["English", "Skip"]),
                results.append,
            )
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
        self.assertEqual(results, [None])


class TestHomeNavigation(unittest.IsolatedAsyncioTestCase):
    """Arrow navigation and focus highlight on the home screen"""

    class _App(App):
        CSS = tui.APP_CSS
        home_cache = None

    HOME_CACHE = [
        {
            "title": "Featured",
            "items": [
                {
                    "title": "Demo One",
                    "slug": "demo-one-2024",
                    "contentType": "movie",
                    "releaseDate": "2024-01-01",
                    "voteAverage": "8.0",
                },
                {
                    "title": "Demo Two",
                    "slug": "demo-two-2024",
                    "contentType": "movie",
                    "releaseDate": "2024-01-01",
                    "voteAverage": "7.0",
                },
            ],
        }
    ]

    async def _open_home(self, pilot):
        app = pilot.app
        app.home_cache = self.HOME_CACHE
        await app.push_screen(HomeScreen(None))
        await pilot.pause()
        return app.screen

    async def test_right_and_left_switch_focus(self):
        app = self._App()
        async with app.run_test(size=(100, 30)) as pilot:
            home = await self._open_home(pilot)

            await pilot.press("right")
            await pilot.pause()
            self.assertTrue(home.query_one("#items").has_focus)

            await pilot.press("left")
            await pilot.pause()
            self.assertTrue(home.query_one("#sections").has_focus)

    async def test_focus_shows_accent_highlight(self):
        """→ must move the focused highlight into the title list."""
        import html
        import re

        def highlighted_rows(svg):
            # Textual 8 exports styles as `terminal-…-rN { fill: …; font-weight: bold }`
            # classes (no filled rects); bold marks the highlighted row.
            rules = {
                m.group(1): m.group(2)
                for m in re.finditer(r"\.(terminal-[\w-]+)\s*\{([^}]*)\}", svg)
            }
            return [
                html.unescape(m.group(2)).replace("\xa0", " ").strip()
                for m in re.finditer(
                    r'class="(terminal-[^"]+)"[^>]*>([^<]+)<', svg
                )
                if "font-weight: bold" in rules.get(m.group(1), "")
                and "matrix" not in m.group(1)
                and "title" not in m.group(1)
            ]

        app = self._App()
        async with app.run_test(size=(100, 30)) as pilot:
            await self._open_home(pilot)

            # While the sections list is focused the highlight is in it.
            self.assertTrue(
                any(r.startswith("Featured") for r in highlighted_rows(app.export_screenshot()))
            )

            await pilot.press("right")
            await pilot.pause()

            # After → the highlight must be inside the title list.
            self.assertTrue(
                any(r.startswith("Demo One") for r in highlighted_rows(app.export_screenshot())),
                "title list should show the focused highlight",
            )


class TestModalsAreTransparent(unittest.IsolatedAsyncioTestCase):
    """Modal popups dim the screen underneath instead of blanking it"""

    class _App(App):
        CSS = tui.APP_CSS
        home_cache = TestHomeNavigation.HOME_CACHE

    async def test_underlying_screen_visible_behind_modal(self):
        app = self._App()
        async with app.run_test(size=(100, 30)) as pilot:
            await app.push_screen(HomeScreen(None))
            await pilot.pause()
            await app.push_screen(
                ListModalScreen("Select quality", ["720p", "1080p"], "Video quality")
            )
            await pilot.pause()
            svg = app.export_screenshot().replace("&#160;", " ")
            self.assertIn("Select quality", svg)
            # The screen underneath is still rendered (dimmed) behind it.
            self.assertIn("IDLIX — Home", svg)


class TestCleanupAfterSuccess(unittest.TestCase):
    """Successful downloads remove .state/.segments resume artifacts"""

    def setUp(self):
        self.downloader = MajorPlayDownloader()

    @contextmanager
    def _chdir(self, path):
        original = os.getcwd()
        os.chdir(path)
        try:
            yield
        finally:
            os.chdir(original)

    def test_series_episode_cleanup_removes_state_and_segments(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._chdir(tmpdir):
            paths = MajorPlayDownloader.output_paths("Berlin", 2023, 1, 1)
            os.makedirs(paths['segments_dir'])
            os.makedirs(os.path.dirname(paths['state_file']))
            with open(paths['state_file'], 'w') as f:
                f.write('{}')
            with open(os.path.join(paths['segments_dir'], 'x.m4s'), 'wb') as f:
                f.write(b'x')

            self.downloader.cleanup_completed(paths)

            self.assertFalse(os.path.exists(paths['state_file']))
            self.assertFalse(os.path.exists(paths['segments_dir']))
            season_dir = "output/Berlin (2023)/Season 01"
            self.assertFalse(os.path.exists(f"{season_dir}/.state"))
            self.assertFalse(os.path.exists(f"{season_dir}/.segments"))

    def test_cleanup_keeps_other_episodes_artifacts(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._chdir(tmpdir):
            first = MajorPlayDownloader.output_paths("Berlin", 2023, 1, 1)
            second = MajorPlayDownloader.output_paths("Berlin", 2023, 1, 2)
            for paths in (first, second):
                os.makedirs(paths['segments_dir'], exist_ok=True)
                os.makedirs(os.path.dirname(paths['state_file']), exist_ok=True)
                with open(paths['state_file'], 'w') as f:
                    f.write('{}')

            self.downloader.cleanup_completed(first)

            self.assertFalse(os.path.exists(first['state_file']))
            self.assertTrue(os.path.exists(second['state_file']))
            season_dir = "output/Berlin (2023)/Season 01"
            self.assertTrue(os.path.isdir(f"{season_dir}/.state"))
            self.assertTrue(os.path.isdir(f"{season_dir}/.segments"))

    def test_movie_cleanup_keeps_output_only(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            self._chdir(tmpdir),
            patch.dict(os.environ, {}, clear=True),
        ):
            paths = MajorPlayDownloader.output_paths("Toy Story 5", 2026)
            self.assertEqual(
                paths['output'], "output/Toy Story 5 (2026).mkv"
            )
            os.makedirs(paths['segments_dir'], exist_ok=True)
            os.makedirs(os.path.dirname(paths['state_file']), exist_ok=True)
            with open(paths['state_file'], 'w') as f:
                f.write('{}')
            with open(paths['output'], 'w') as f:
                f.write('mkv')

            self.downloader.cleanup_completed(paths)

            self.assertFalse(os.path.exists(paths['state_file']))
            self.assertFalse(os.path.exists(paths['segments_dir']))
            self.assertTrue(os.path.exists(paths['output']))


if __name__ == '__main__':
    unittest.main()
