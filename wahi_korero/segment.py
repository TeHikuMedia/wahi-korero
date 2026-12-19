"""
Adapted from https://github.com/wiseman/py-webrtcvad/blob/master/example.py
"""

import json
import logging
from collections import deque
from math import ceil
from os import path
from tempfile import NamedTemporaryFile

import webrtcvad

from .exceptions import ConfigError, FormatError
from .utils import open_audio

logger = logging.getLogger()

# Default parameters that you can use to create your own `Segmenter` objects.
DEFAULT_CONFIG = {
    "frame_duration_ms": 10,
    "threshold_silence_ms": 30,
    "threshold_voice_ms": 270,
    "buffer_length_ms": 300,
    "aggression": 3,
    "squash_rate": 4000,
}


def default_segmenter():
    """
    Returns a `Segmenter` which uses some default, hand-picked parameters.
    :return: `Segmenter`
    """
    return Segmenter(**DEFAULT_CONFIG)


class _Frame(object):
    """Represents a single frame of audio data."""

    def __init__(self, timestamp, duration_s, wr, nf):
        self.bytes = wr.readframes(nf)
        self.timestamp = timestamp
        self.duration = duration_s

    def __str__(self):
        return "Frame(..., timestamp={}, duration={})".format(
            self.timestamp, self.duration
        )


def _frame_generator(frame_duration_ms, audio, overlap_ms=0) -> _Frame:
    """
    Construct a generator which yields successive frames of an audio track.

    :param audio: an `AudioSegment`.
    :param overlap_ms: if set, frames will overlap.
    :return: a generator which yields `Frame` objects.
    """

    # NOTE: PCM audio is made up of a collection of what it calls frames, each of which contains one sample per
    # channel (where the size of a sample is `sample_width`). To avoid confusion, we call these `PCM frames`.

    # TODO check frame sizes

    if overlap_ms < 0 or overlap_ms >= frame_duration_ms:
        raise ValueError(
            "Must have `0 <= overlap_ms < frame_duration_ms`, but have `0 <= {} < {}`.".format(
                overlap_ms, frame_duration_ms
            )
        )

    wave_reader = audio.get_wave_reader()
    total_frames = wave_reader.getnframes()
    frame_duration_s = frame_duration_ms / 1000.0
    step_duration_s = (frame_duration_ms - overlap_ms) / 1000.0

    timestamp = 0.0  # location in the PCM data, stepping in seconds
    num_frames = int(audio.frame_rate * frame_duration_ms / 1000)
    fp = audio.get_file_path()
    frame_position = 0

    while frame_position <= total_frames:
        yield _Frame(timestamp, frame_duration_s, wave_reader, num_frames)
        timestamp = round(timestamp + step_duration_s, 3)
        frame_position = frame_position + num_frames + 1


def frame_stream(frame_duration_ms, audio_fpath, output_audio=False, overlap_ms=0):
    """
    Produces a generator which yields successive segments of a specified frame size.
    :param frame_duration_ms: the size of the frames (in ms).
    :param audio_fpath: location of the audio to segment.
    :param output_audio: whether or not the voiced segments should be extracted into separate `AudioSegment` \
        objects.
    :param overlap_ms: frames are allowed to overlap. If set, then the distance between the start of frames will be \
        `frame_duration_ms - overlap`. Otherwise there will be no overlap between frames.
    :return: a generator which yields pairs `(segment, audio)`. A segment is a tuple `(start, stop)`, where `start` \
        and `stop` are timestamps (in seconds) in the track. If `output_audio` is set, then `audio` will be a \
        `pydub.AudioSegment` containing the appropriate audio, extracted from the input track; otherwise, `audio` \
        will be `None`.
    """
    audio = open_audio(audio_fpath)
    fg = _frame_generator(frame_duration_ms, audio, overlap_ms=overlap_ms)
    for frame in fg:
        start = round(frame.timestamp, 3)
        end = round(frame.timestamp + frame.duration, 3)
        seg = start, end
        if output_audio:
            yield seg, audio[start * 1000 : end * 1000]
        else:
            yield seg, None


def frame_audio(
    frame_duration_ms,
    audio_fpath,
    output_dir,
    output_audio=True,
    overlap_ms=0,
    verbose=True,
):
    """
    Segments an audio file into a number of fixed-width frames.

    :param frame_duration_ms: how long each frame should be.
    :param audio_fpath: location of the audio to segment.
    :param output_dir: directory where the segmented tracks and data should be output.
    :param output_audio: if set, each frame will be saved as a separate audio track.
    :param overlap_ms: if set, frames will overlap by this amount.
    :param verbose: if set, this function will print to stdout as it runs.
    :return: `None`
    """
    if type(output_dir) != str:
        raise TypeError(
            "Output directory must be a `str`, but it's a `{}`".format(type(output_dir))
        )
    if not path.exists(output_dir):
        raise FileNotFoundError(
            "Output directory `{}` doesn't exist.".format(output_dir)
        )
    if not path.exists(audio_fpath):
        raise FileNotFoundError("Input file `{}` doesn't exist.".format(audio_fpath))
    if type(output_audio) is not bool:
        raise TypeError(
            "`output_audio` flag must be a `bool`, but it's a `{}`".format(
                type(output_audio)
            )
        )
    if type(verbose) is not bool:
        raise TypeError(
            "`verbose` flag must be a `bool`, but it's a `{}`".format(type(verbose))
        )

    fs = frame_stream(
        frame_duration_ms, audio_fpath, output_audio=output_audio, overlap_ms=overlap_ms
    )

    seg_data = _SegData(audio_fpath)
    for i, (seg, audio) in enumerate(fs):
        additional_kvs = {}
        if output_audio:
            fname = "seg-%005d.wav" % i
            output_fpath = path.join(output_dir, fname)
            if verbose:
                logger.debug("Writing {}".format(output_fpath))
            audio.export(output_fpath, audio_format="wav")
            additional_kvs["fname"] = fname
        start, end, _ = seg
        seg_data.add(start, end, additional_kvs)

    seg_data.save_to_file(
        output_fpath=path.join(output_dir, "segments.json"),
        verbose=verbose,
    )


class _SegData(object):

    def __init__(self, fpath):
        self.duration_seconds = round(
            open_audio(fpath).duration_seconds, 3
        )  # round to ms
        self.num_segs = 0
        self.track_name = path.basename(fpath)
        self.segments = []
        self.kvs = {}

    def add(self, start, end, additional_kvs=None):
        if additional_kvs is None:
            additional_kvs = {}

        args = {"start": start, "end": end}
        for key in additional_kvs.keys():
            args[key] = additional_kvs[key]

        self.segments.append(args)
        self.num_segs += 1

    def save_to_file(self, output_fpath, verbose=True):
        with open(output_fpath, "w+") as json_file:
            if verbose:
                logger.debug("Writing {}".format(output_fpath))
            data = self.to_json()
            json_file.write(
                json.dumps(data, indent=2)
            )  # pretty prints to the JSON file; might be inefficient

    def to_json(self):
        return {
            "track_duration": self.duration_seconds,
            "num_segments": self.num_segs,
            "track_name": self.track_name,
            "segments": self.segments,
        }

    def __str__(self):
        return self.to_json().__str__()

    def __repr__(self):
        return self.to_json().__repr__()


class Segmenter(object):
    """
    A `Segmenter` is used to extract segments of voiced speech from an audio track. It uses a sliding-buffer algorithm,
    deciding whether or not a section of audio is a segment based on the proportion of voiced frames in the buffer.

    The following parameters can be configured:
        - `frame_duration_ms`: the segmenter works by considering whether sequences of audio frames in the track are \
            voiced or not. This is the length of a single frame in milliseconds. The value must be 10, 20, or 30.
        - `buffer_length_ms`: the segmenter looks at this many frames at once. If enough of them are voiced, it starts \
            gathering them into a segment. If it gathering frames and enough of the frames in the buffer are unvoiced, \
            it outputs the frames gathered into a segment. The value must be a multiple of `frame_duration_ms`.
        - `threshold_silence_ms`: when the segmenter is gathering frames into a segment and sees this many seconds of \
            silence in the buffer, it will output the segment. The value must be a multiple of `frame_duration_ms` and \
            less than `buffer_length_ms`.
        - `threshold_voice_ms`: when the segmenter is not gathering frames and sees this many seconds of voice \
            activity in the buffer, it will begin gathering frames into a segment. The value must be a multiple of \
            `frame_duration_ms` and less than `buffer_length_ms`.
        - `aggression`: the segmenter can perform some noise filtering. Possible values are 1 (least aggressive), 2, \
            or 3 (most aggressive).
        - `squash_rate`: the segmenter will transcode the audio to this sample rate before segmenting it. This can \
            help minimise noises not in the frequency of human speech. Can be omitted.
    """

    def __init__(
        self,
        frame_duration_ms,
        threshold_silence_ms,
        threshold_voice_ms,
        buffer_length_ms,
        aggression=1,
        squash_rate=None,
        caption_threshold=None,
        min_caption_len_ms=None,
        max_caption_len_ms=None,
        target_caption_len_ms=None,
    ):

        self.frame_duration_ms = frame_duration_ms
        self.threshold_silence_ms = threshold_silence_ms
        self.threshold_voice_ms = threshold_voice_ms
        self.buffer_length_ms = buffer_length_ms
        self.aggression = aggression
        self.squash_rate = squash_rate
        self.caption_threshold = caption_threshold
        self.min_caption_len_ms = min_caption_len_ms
        self.max_caption_len_ms = max_caption_len_ms
        self.target_caption_len_ms = target_caption_len_ms
        self._check_parameters()

    def _check_parameters(self):
        """
        Check whether the parameters of this Segmenter are valid.
        :return: None
        :raise ConfigError: if the parameters are invalid.
        """

        if self.buffer_length_ms % self.frame_duration_ms != 0:
            raise ConfigError(
                "PADDING_DURATION_MS ({}) must be a multiple of frame_duration_ms ({})".format(
                    self.buffer_length_ms, self.frame_duration_ms
                )
            )
        if self.threshold_voice_ms % self.frame_duration_ms != 0:
            raise ConfigError(
                "THRESHOLD_DURATION_MS ({}) must be a multiplier of frame_duration_ms ({})".format(
                    self.threshold_voice_ms, self.frame_duration_ms
                )
            )
        if self.threshold_silence_ms % self.frame_duration_ms != 0:
            raise ConfigError(
                "threshold_silence_ms ({}) must be a multiple of frame_duration_ms ({})".format(
                    self.threshold_silence_ms, self.frame_duration_ms
                )
            )
        if self.threshold_silence_ms > self.buffer_length_ms:
            raise ConfigError(
                "threshold_silence_ms ({}) must not be larger than buffer_length_ms ({})".format(
                    self.threshold_silence_ms, self.buffer_length_ms
                )
            )
        if self.threshold_voice_ms > self.buffer_length_ms:
            raise ConfigError(
                "threshold_voice_ms ({}) must not be larger than buffer_length_ms ({})".format(
                    self.threshold_voice_ms, self.buffer_length_ms
                )
            )
        if self.min_caption_len_ms and not self.caption_threshold:
            raise ConfigError(
                "min_caption_len_ms is set, but caption_threshold is not."
            )

    def _preprocess_audio(self, audio):
        """
        Process an `AudioSegment`, obtaining a new `AudioSegment` guaranteed to have 1 channel (mono), a sample width \
        of 2, and a sample rate of 8000Hz, 16000Hz, or 32000Hz.

        The optional `desired_sample_rate` doesn't have to be one of these three values; if you pass in something \
        different, the track will be converted to that sample rate, and then converted up to the nearest sample rate \
        in 8/16/32kHz. If you leave it as `None`, the track will simply convert down to the nearest sample.

        :param audio: the `AudioSegment` to process.
        :return: the processed `AudioSegment`.
        :raise FormatError: if the audio can't be transcoded to the appropriate format.
        """

        # First turn audio into valid wav pcm
        audio.set_format(["-acodec", "pcm_s16le", "-ac", "1", "-f", "wav"], ext="wav")

        valid_sample_rates = (32000, 16000, 8000)

        if self.squash_rate is not None:
            audio.set_frame_rate(self.squash_rate)
            new_fr = next(
                fr for fr in reversed(valid_sample_rates) if fr >= audio.frame_rate
            )
            audio.set_frame_rate(new_fr)
        else:
            if audio.frame_rate < 8000:
                raise FormatError(
                    "Frame rate `{}` is too low; I don't know what to do. If you want to preprocess this"
                    "track, try passing in a `desired_sample_rate`.".format(
                        audio.frame_rate
                    )
                )
            new_fr = next(fr for fr in valid_sample_rates if fr < audio.frame_rate)
            audio.set_frame_rate(new_fr)

        return audio

    def _vad_collector(self, sample_rate, vad, frames: _Frame):
        """
        Construct a generator which will yield segments of voiced audio using a webrtcvad voice-activity detector.

        Uses a sliding window algorithm on a ring buffer of audio frames. When enough voiced frames are in the buffer, \
        we begin gathering frames into a segment. We end the segment when we see enough unvoiced frames in the buffer.

        :param sample_rate: the sample rate of the audio being segmented.
        :param vad: a webrtcvad voice-activity detector.
        :param frames: a generator which yields successive frames of the audio.
        :return: a generator that yields `Segment` objects, and boolean if contains voiced segments
        """

        # Figure out length of the buffer in frames. The start/end will be padded with a buffer length's worth of
        # frames, to help detection of voices at the start/end.
        buffer_len = int(self.buffer_length_ms / self.frame_duration_ms)
        buffer = deque(maxlen=buffer_len)

        # We stop/start collecting frames into a segment depending on how much of the buffer is voiced. The precise
        # amount is specified in milliseconds by the user when creating the Segmenter. Figure out how it is in frames.
        threshold_silence = int(self.threshold_silence_ms / self.frame_duration_ms)
        threshold_voice = int(self.threshold_voice_ms / self.frame_duration_ms)

        # Track whether or not we are currently gathering frames into a segment.
        collecting_voiced_frames = False

        # Holds the frames being gathered into a segment.
        voiced_frames = []
        silence_frames = []

        # For captioning, we want to yield silence
        yield_silence = False
        if self.caption_threshold:
            yield_silence = True
        silence_segment_min_duration = 3  # seconds
        if self.min_caption_len_ms:
            silence_segment_min_duration = self.min_caption_len_ms / 1000

        for i, frame in enumerate(frames):

            # `is_speech` does a non-backwards compatible division operation, but casts it to `int` which makes it
            # compatible. See: https://github.com/wiseman/py-webrtcvad/blob/master/webrtcvad.py
            is_speech = vad.is_speech(frame.bytes, sample_rate)

            # Add frame to the buffer. If enough of the frames are voiced, start collecting frames into a segmenter. Any
            # frames currently in the buffer are part of this new segment.
            if not collecting_voiced_frames:
                buffer.append((frame, is_speech))
                silence_frames.append(frame)

                num_voiced = len([f for f, spoken in buffer if spoken])
                if num_voiced > threshold_voice:
                    collecting_voiced_frames = True
                    if (
                        yield_silence
                        and len(silence_frames) * frame.duration
                        >= silence_segment_min_duration
                    ):
                        # ideally we remove the voiced from the buffer
                        ind = [i[1] for i in buffer].index(True)
                        start_frame, _ = buffer[ind]
                        frame_index = silence_frames.index(start_frame)
                        yield (
                            silence_frames[0].timestamp,
                            silence_frames[frame_index].timestamp,
                            False,
                        )
                        for i in range(frame_index + 1, len(silence_frames)):
                            voiced_frames.append(silence_frames[i])
                    else:
                        for f, _ in buffer:
                            voiced_frames.append(f)
                    silence_frames = []
                    buffer.clear()

                else:

                    if (
                        self.max_caption_len_ms
                        and len(silence_frames) * frame.duration
                        > self.max_caption_len_ms / 1000
                    ):
                        yield (
                            silence_frames[0].timestamp,
                            silence_frames[-1].timestamp,
                            False,
                        )
                        silence_frames = []
                        buffer.clear()

            # If enough of the buffer is unvoiced, we've reached the end of this segment. Yield the data we've gathered
            # so far and reset the above variables.
            else:

                voiced_frames.append(frame)
                buffer.append((frame, is_speech))
                num_unvoiced = len([f for f, spoken in buffer if not spoken])
                if num_unvoiced > threshold_silence:
                    collecting_voiced_frames = False
                    yield voiced_frames[0].timestamp, voiced_frames[-1].timestamp, True
                    buffer.clear()
                    voiced_frames = []

        # If we have any leftover voiced audio when we run out of input, yield it.
        if voiced_frames:
            yield voiced_frames[0].timestamp, voiced_frames[-1].timestamp, True
        elif yield_silence:
            if len(silence_frames) >= 2:
                yield silence_frames[0].timestamp, silence_frames[-1].timestamp, False

    def segment_stream(
        self, audio_fpath, output_audio=False, _aggression=None, offset=0
    ):
        """
        Create a generator which segments the audio at `audio_fpath`, yielding successive segments.

        :param audio_fpath: location of the audio to segment.
        :param output_audio: whether or not the voiced segments should be extracted into separate `AudioSegment`
            objects.
        :return: a generator which yields pairs `(segment, audio)`. A segment is a tuple `(start, stop)`, where `start`
            and `stop` are timestamps (in seconds) in the track. If `output_audio` is set, then `audio` will be a
            `pydub.AudioSegment` containing the appropriate audio, extracted from the input track; otherwise, `audio`
            will be `None`.
        :raise ConfigError: if invalid parameters have been specified for the `Segmenter`.
        :raise FileNotFoundError: if `audio_fpath` doesn't exist.
        :raise FormatError: if the format of the file at `audio_fpath` isn't supported.
        :raise TypeError: if arguments of the wrong type have been passed to this function.
        """

        # Preprocess the audio so we can send it to VAD. This usually tarnishes the quality, so keep the original
        # around so at the end we can extract the segments from it and retain their quality.
        og_audio = open_audio(audio_fpath)
        audio = self._preprocess_audio(og_audio)

        # Set up the VAD, frame generator, and segment generator. Wrap with captioning, if that option has been set.
        frames = _frame_generator(self.frame_duration_ms, audio)
        if not _aggression:
            aggression = self.aggression
        else:
            aggression = _aggression
        vad = webrtcvad.Vad(aggression)
        segments = self._vad_collector(audio.frame_rate, vad, frames)

        if self.caption_threshold is not None:
            segments = self._caption_generator(
                segments, audio.duration_milliseconds, 0, _aggression
            )
            if (
                self.min_caption_len_ms is not None
                or self.max_caption_len_ms is not None
            ):

                # Use adaptive regression if max length
                if self.max_caption_len_ms and aggression < 3:
                    # logger.debug("\t" * int(aggression - 1), "break max", aggression, offset)
                    segments = self._enforce_max_length(
                        self._caption_merger(segments), og_audio, aggression + 1, offset
                    )

                segments = self._caption_merger(segments)

        for segment in segments:
            if _aggression:
                # Since we pass aggression, this is a recursive call
                yield segment
            elif not output_audio:
                yield segment, None
            else:
                yield segment, og_audio[segment[0] * 1000 : segment[1] * 1000]

    def segment_audio(self, audio_fpath, output_dir, output_audio=True, verbose=True):
        """
        Segments the audio at the given filepath.

        :param audio_fpath: location of the audio to segment.
        :param output_dir: directory where the segmentation tracks and data should be output.
        :param output_audio: if set, the segments will be extracted from the audio and saved separately.
        :param verbose: if set, this function will print to stdout.
        :return: `None`
        :raise ConfigError: if invalid parameters have been specified for the `Segmenter`.
        :raise FileNotFoundError: if `audio_fpath` or `output_dir` don't exist.
        :raise FormatError: if the format of the file at `audio_fpath` isn't supported.
        :raise TypeError: if arguments of the wrong type have been passed to this function.
        """
        if type(output_dir) != str:
            raise TypeError(
                "Output directory must be a `str`, but it's a `{}`".format(
                    type(output_dir)
                )
            )
        if not path.exists(output_dir):
            raise FileNotFoundError(
                "Output directory `{}` doesn't exist.".format(output_dir)
            )
        if not path.exists(audio_fpath):
            raise FileNotFoundError(
                "Input file `{}` doesn't exist.".format(audio_fpath)
            )
        if type(output_audio) is not bool:
            raise TypeError(
                "`output_audio` flag must be a `bool`, but it's a `{}`".format(
                    type(output_audio)
                )
            )
        if type(verbose) is not bool:
            raise TypeError(
                "`verbose` flag must be a `bool`, but it's a `{}`".format(type(verbose))
            )

        stream = self.segment_stream(audio_fpath, output_audio)

        seg_data = _SegData(audio_fpath)
        for i, (seg, audio) in enumerate(stream):
            additional_kvs = {}
            if output_audio:
                fname = "seg-%005d.wav" % i
                output_fpath = path.join(output_dir, fname)
                if verbose:
                    logger.debug("Writing {}".format(output_fpath))
                audio.export(output_fpath, audio_format="wav")
                additional_kvs["fname"] = fname
            start, end, _ = seg
            seg_data.add(start, end, additional_kvs)

        seg_data.save_to_file(
            output_fpath=path.join(output_dir, "segments.json"),
            verbose=verbose,
        )

    def _caption_generator(
        self,
        segment_stream,
        track_length_ms,
        caption_start=0,
        _aggression=None,
    ):
        """
        Creates "captions" from a vad generator
        """
        if self.caption_threshold is None:
            raise ValueError(
                "Trying to call _caption_generator, but Segmenter doesn't have captioning enabled."
            )

        threshold = self.caption_threshold / 1000  # convert to seconds
        seg = next(segment_stream)
        caption = caption_start, seg[1], seg[2]
        # Repeatedly merge segments until we don't hit the threshold and are over the min_len.
        for seg in segment_stream:
            gap_between_captions = seg[0] - caption[1]

            # If we're recursing aggression, we should lower threshold.
            threshold_factor = 1 if not _aggression else _aggression

            # Merge captions if within threshold distance of each other
            if gap_between_captions < (threshold / threshold_factor):
                # check merging doesn't go over max_caption_len, mainly for long silences
                if (
                    self.max_caption_len_ms
                    and seg[1] - caption[0] > self.max_caption_len_ms / 1000
                ):
                    # take care of gap between caps
                    caption = caption[0], seg[0], caption[2]
                    yield caption
                    caption = seg
                else:
                    caption = caption[0], seg[1], seg[2]

            else:
                # Both captions voiced
                if caption[2] and seg[2]:

                    half_distance = (
                        float(gap_between_captions) / 2
                    )  # half goes to previous segment, half to next
                    caption = caption[0], caption[1] + half_distance, caption[2]
                    yield caption
                    caption = seg[0] - half_distance, seg[1], seg[2]

                # left not voiced, right voiced, all goes to previous
                elif not caption[2] and seg[2]:
                    # don't merge both if max_len
                    if (
                        self.max_caption_len_ms
                        and seg[0] - caption[0] > self.max_caption_len_ms / 1000
                    ):
                        # handle the gap?
                        yield caption

                        # if there's a large gap between these two, yield it
                        if gap_between_captions > threshold:
                            caption = caption[1], seg[0], caption[2]
                            yield caption
                            caption = seg
                        else:

                            caption = caption[1], seg[0], seg[2]
                    else:

                        caption = caption[0], seg[0], seg[2]
                        yield caption
                        caption = seg

                # left voiced, right not voiced
                elif caption[2] and not seg[2]:
                    # Handle gap
                    # Check gap can merge left

                    if (
                        self.max_caption_len_ms
                        and seg[0] - caption[0] <= self.max_caption_len_ms / 1000
                    ):
                        caption = (
                            caption[0],
                            seg[0],
                            seg[2],
                        )  # send unvoiced seg[2] so merger handles
                        yield caption
                        caption = seg

                    # otherwise yield it
                    elif not self.max_caption_len_ms and self.caption_threshold:
                        # captioning on, No max set, left merge voiced when
                        caption = caption[0], seg[0], False
                        yield caption
                        caption = seg

                    else:
                        caption = caption[0], caption[1], caption[2]
                        yield caption
                        caption = caption[1], seg[0], caption[2]

                # Both not voiced, merge
                else:
                    if (
                        self.max_caption_len_ms
                        and seg[1] - caption[0] > self.max_caption_len_ms / 1000
                    ):

                        # right merge, gaps between silence
                        if round(caption[1] - caption[0]) <= 1:
                            caption = caption[0], seg[0], caption[2]
                        else:
                            caption = caption[0], caption[1], caption[2]
                        yield caption
                        caption = caption[1], seg[0], seg[2]
                    else:
                        caption = caption[0], seg[1], seg[2]

        # Close off the end
        end = track_length_ms / 1000
        gap_between_captions = end - caption[0]
        if self.max_caption_len_ms and gap_between_captions >= self.max_caption_len_ms:
            mid = caption[1] + self.max_caption_len_ms
            caption = caption[0], mid, seg[2]
            yield caption
            caption = mid, end, seg[2]
            yield caption
        else:
            caption = caption[0], end, seg[2]
            yield caption

    def _caption_merger(self, caption_gen):
        """
        NOTE: probably need to refactor this since adding the enforce max.
        only merge up until target, if no target then continue, then just use enforce max
        unless we thing if they don't set a target and then provide a max... well what do we do then?
        maybe we need to be more specific about what these two parameters offer and don't.
        """
        min_len = self.min_caption_len_ms / 1000 if self.min_caption_len_ms else None
        max_len = self.max_caption_len_ms / 1000 if self.max_caption_len_ms else None

        # If a target length is supplied, then we merge up to that length
        if self.target_caption_len_ms:
            max_len = self.target_caption_len_ms / 1000

        if not min_len and not max_len:
            yield caption_gen

        caption = next(caption_gen, None)
        silence_state = False

        while (caption2 := next(caption_gen, None)) is not None:
            two_cap_dist = caption2[1] - caption[0]
            prev_cap_dist = caption[1] - caption[0]

            if min_len and prev_cap_dist >= min_len:
                if not max_len:
                    if caption[2] and not caption2[2]:
                        # voiced => not voiced transition, merge backwards
                        caption = caption[0], caption2[1], caption[2]
                        yield caption
                        caption = caption2[1], caption2[1], caption[2]
                    else:
                        yield caption
                        caption = caption2
                else:

                    #  left voiced    right silent, don't merge
                    if caption[2] and not caption2[2]:

                        if two_cap_dist < max_len:
                            caption = caption[0], caption2[1], caption2[2]
                        else:

                            yield caption
                            caption = caption2  # caption2[0], caption2[1], caption[2]
                    # left silent     right voiced, merge
                    elif not caption[2] and caption2[2]:
                        if two_cap_dist >= max_len:

                            yield caption
                            caption = (
                                caption2[0],
                                caption2[1],
                                False,
                            )  # actually unvoiced

                            silence_state = True
                        elif silence_state:  # fynny state
                            silence_state = False
                            yield caption
                            caption = caption2
                        else:
                            caption = caption[0], caption2[1], caption2[2]
                    # both voiced
                    elif caption[2] and caption2[2]:
                        # merge
                        if two_cap_dist < max_len:
                            caption = caption[0], caption2[1], caption2[2]
                        else:
                            yield caption
                            caption = caption2
                    # both silent:
                    elif not caption[2] and not caption2[2]:
                        # merge
                        if two_cap_dist < max_len:
                            caption = caption[0], caption2[1], caption2[2]
                        else:
                            yield caption
                            caption = caption2

            # caption not long enough
            elif min_len and prev_cap_dist < min_len:
                # merge will break max_limit
                if max_len and two_cap_dist > max_len:
                    if self.target_caption_len_ms:
                        # We may recurse and make this smaller
                        caption = caption[0], caption2[1], caption[2]
                        yield caption
                        caption = caption2[1], caption2[1], caption2[2]
                    else:
                        caption = caption[0], caption2[0], caption[2]
                        yield caption
                        caption = caption2
                else:
                    caption = caption[0], caption2[1], caption2[2]

            else:
                # min_len not used, max_len set
                if max_len and two_cap_dist >= max_len:
                    yield caption
                    caption = caption2
                else:
                    # min not set, max is set, so what, do we merge them?
                    # doesn't make sense does it?
                    caption = caption[0], caption2[1], caption2[2]

        yield caption

    def enable_captioning(
        self,
        caption_threshold_ms,
        min_caption_len_ms=None,
        max_caption_len_ms=None,
        target_caption_len_ms=None,
    ):
        """
        Enable captioning on this `Segmenter`. After segmenting a track, it will merge segments within
        `caption_threshold_ms` of each other. Any silence is distributed between the segments on either side.

        :param caption_threshold_ms: segments within this many milliseconds of each other are merged.
        :param min_caption_len_ms: optional argument. If set, an attempt wil be made to greedily merge captions shorter
            than this amount.
        :param max_caption_len_ms: optional argument. If set, an attempt wil be made to ensure captions not longer than this.
        :raise ConfigError: if invalid arguments have been specified.
        :raise TypeError: if arguments of the wrong type are passed to this function.
        """
        if type(caption_threshold_ms) is not int:
            raise TypeError(
                "`enable_captioning` must be called with `caption_threshold_ms` as an `int`, but it was"
                " called with a `{}`".format(type(caption_threshold_ms))
            )
        if type(min_caption_len_ms) not in [int, type(None)]:
            raise TypeError(
                "`enable_captioning` must be called with `min_caption_len_ms` as an `int`, but it was"
                " called with a `{}`".format(type(min_caption_len_ms))
            )
        if type(max_caption_len_ms) not in [int, type(None)]:
            raise TypeError(
                f"`enable_captioning` must be called with `max_caption_len_ms` as an `int`, but it was"
                f" called with a `{type(min_caption_len_ms)}`"
            )
        if type(target_caption_len_ms) not in [int, type(None)]:
            raise TypeError(
                f"`enable_captioning` must be called with `max_caption_len_ms` as an `int`, but it was"
                f" called with a `{type(min_caption_len_ms)}`"
            )
        if caption_threshold_ms < 0:
            raise ConfigError(
                "`enable_captioning` must be called with "
                f"`caption_threshold_ms` >= 0, but it is `{caption_threshold_ms}`"
            )
        if min_caption_len_ms is not None and min_caption_len_ms < 0:
            raise ConfigError(
                "`enable_captioning` must be called with `min_caption_len_ms`"
                f"> 0, but it is `{min_caption_len_ms}`"
            )
        if max_caption_len_ms is not None and max_caption_len_ms < 0:
            raise ConfigError(
                "`enable_captioning` must be called with `max_caption_len_ms`"
                f"> 0, but it is `{max_caption_len_ms}`"
            )
        if target_caption_len_ms is not None and target_caption_len_ms <= 0:
            raise ConfigError(
                "`enable_captioning` must be called with `max_caption_len_ms`"
                f"> 0, but it is `{max_caption_len_ms}`"
            )
        if (
            max_caption_len_ms is not None
            and min_caption_len_ms is not None
            and max_caption_len_ms <= min_caption_len_ms
        ):
            raise ConfigError(
                "`enable_captioning` must be called with "
                "`min_caption_len_ms` < `max_caption_len_ms`"
            )
        if (
            target_caption_len_ms is not None
            and min_caption_len_ms is not None
            and target_caption_len_ms <= min_caption_len_ms
        ):
            raise ConfigError(
                "`enable_captioning` must be called with "
                "`min_caption_len_ms` < `target_caption_len_ms`"
            )
        if (
            target_caption_len_ms is not None
            and max_caption_len_ms is not None
            and target_caption_len_ms > max_caption_len_ms
        ):
            raise ConfigError(
                "`enable_captioning` must be called with "
                "`target_caption_len_ms` < `max_caption_len_ms`"
            )
        self.caption_threshold = float(caption_threshold_ms)
        self.min_caption_len_ms = (
            float(min_caption_len_ms) if min_caption_len_ms else None
        )
        self.max_caption_len_ms = (
            float(max_caption_len_ms) if max_caption_len_ms else None
        )
        self.target_caption_len_ms = (
            float(target_caption_len_ms) if target_caption_len_ms else None
        )

    def disable_captioning(self):
        """Disables captioning on this segmenter. Captioning can be turned on with `enable_captioning`."""
        self.caption_threshold = None

    def _enforce_max_length(self, segments, audio, aggression, offset=0):
        """
        For captions whose length is too long, we apply an adaptive regression.
        """
        print("enforcing max length at ", aggression)
        max_len = ceil((self.max_caption_len_ms + self.caption_threshold) / 1000)

        prev_seg = None
        seg = None
        segment = next(segments, None)
        next_segment = None
        recursed = False
        while segment is not None:
            next_segment = next(segments, None)

            logger.debug(
                "1." + "\t" * int(aggression - 1),
                segment,
                next_segment,
                f"offset = {offset}",
            )

            if segment[1] - segment[0] > max_len:
                recursed = True
                logger.debug("this")
                sub_offset = offset + segment[0]
                logger.debug(
                    "2." + "\t" * int(aggression - 1),
                    "recurse with sub_offset",
                    sub_offset,
                )
                logger.debug(
                    "3." + "\t" * int(aggression - 1),
                    f"{segment[0] + 0}, {segment[1] + 0}",
                    "<== breaking down",
                )
                sliced_audio = audio[segment[0] * 1000 : segment[1] * 1000]
                with NamedTemporaryFile(suffix=".wav") as sub_audio:

                    sliced_audio.export(sub_audio.name)
                    sub_segments = self.segment_stream(
                        sub_audio.name, _aggression=aggression, offset=sub_offset
                    )

                    prev_seg = next(sub_segments)
                    while (seg := next(sub_segments, None)) is not None:
                        logger.debug("4.0" + "\t" * int(aggression - 1), prev_seg, seg)

                        if seg[0] < prev_seg[0] and seg[1] < prev_seg[1]:
                            # logger.debug(
                            #     "4.0.1" + "\t" * int(aggression - 1),
                            #     "Edge case, not sure how we get here.",
                            # )
                            continue

                        if (
                            self.min_caption_len_ms
                            and (seg[1] - seg[0]) < self.min_caption_len_ms / 1000
                        ):
                            # logger.debug(
                            #     "4.1" + "\t" * int(aggression - 1), "in a recurse, if segments less than min, merge."
                            # )
                            prev_seg = prev_seg[0], seg[1], seg[2]
                            # this continue justifies the extra checks below outside of this while loop
                            continue

                        # offset is bad if e.g. started recursion at start = 0 and entered another recursion
                        # TODO: use something else but offset.
                        if (
                            offset > 0
                            and self.min_caption_len_ms
                            and (prev_seg[1] - prev_seg[0])
                            < self.min_caption_len_ms / 1000
                        ):
                            # logger.debug(
                            #     "4.2" + "\t" * int(aggression - 1),
                            #     "here we merge leftwards/backwards to prevent small captions",
                            # )
                            prev_seg = (
                                round(prev_seg[0] + segment[0], 8),
                                round(seg[0] + segment[0], 8),
                                prev_seg[2],
                            )
                            yield prev_seg
                            prev_seg = seg[0] + segment[0], seg[1] + segment[0], seg[2]

                        else:
                            logger.debug(
                                "4.3" + "\t" * int(aggression - 1),
                                "TODO: Add explanation",
                            )
                            yield (
                                round(prev_seg[0] + segment[0], 8),
                                round(prev_seg[1] + segment[0], 8),
                                prev_seg[2],
                            )
                            prev_seg = seg
                        logger.debug("5.\t" * int(aggression - 1), prev_seg, seg)

                    # Final yield at end of loop
                    # If 2 nested recurses finish at the end, we need to skip.
                    yield (
                        round(prev_seg[0] + segment[0], 8),
                        round(prev_seg[1] + segment[0], 8),
                        prev_seg[2],
                    )

                # logger.debug("\t" * int(aggression - 1), "exit sub recurse\n")

            else:
                # logger.debug(
                #     "6." + "\t" * int(aggression - 1),
                #     "segment isn't too long, yield the caption, unless...",
                # )
                if prev_seg and prev_seg[1] == segment[1] and next_segment is not None:
                    # logger.debug(
                    #     "6.1" + "\t" * int(aggression - 1),
                    #     "explain why this",
                    # )
                    continue
                if (
                    prev_seg
                    and offset > 0
                    and self.min_caption_len_ms
                    and (prev_seg[1] - prev_seg[0]) < self.min_caption_len_ms / 1000
                ):
                    # logger.debug(
                    #     "6.2" + "\t" * int(aggression - 1),
                    #     "explain this part",
                    # )
                    segment = (
                        round(segment[0], 8),
                        round(next_segment[1], 8),
                        segment[2],
                    )
                    yield segment
                    segment = (
                        round(next_segment[1], 8),
                        round(next_segment[1], 8),
                        segment[2],
                    )
                    continue

                if next_segment is None:
                    # The last segment may need adjustment if our recursion above ends just before this loop.

                    if (
                        prev_seg
                        and abs(prev_seg[0] - segment[0]) < 1
                        and abs(prev_seg[1] - segment[1]) < 1
                    ):
                        # logger.debug(
                        #     "6.3" + "\t" * int(aggression - 1),
                        #     "for some reason, the last segment in the recursion is the same as the last segment",
                        # )
                        segment = prev_seg[1], segment[1], segment[2]

                    elif prev_seg and abs(prev_seg[1] - segment[1]) < 1:
                        # logger.debug(
                        #     "6.4" + "\t" * int(aggression - 1),
                        #     "likewise as above but just for the end time",
                        # )
                        segment = prev_seg[1], segment[1], segment[2]

                    elif prev_seg and prev_seg[1] > segment[1]:
                        # logger.debug(
                        #     "6.5" + "\t" * int(aggression - 1),
                        #     "if our last recursion segment is larger than this one, continue",
                        # )
                        continue

                if (
                    prev_seg
                    and next_segment
                    and abs(prev_seg[0] - segment[0]) < 1
                    and abs(prev_seg[1] - next_segment[1]) < 1
                ):
                    # logger.debug(
                    #     "6.6" + "\t" * int(aggression - 1),
                    #     "If we came out of a recursion that merged backwards and yielded, do not yield again.",
                    # )
                    next_segment = None
                    segment = None
                    continue
                # logger.debug("7." + "\t" * int(aggression - 1), segment)
                yield round(segment[0], 8), round(segment[1], 8), segment[2]

            if aggression == 3:
                print(segment, next_segment)
            if not recursed:
                segment = next_segment
            else:
                print(segment, next_segment)
                segment = None

        logger.debug("\t" * int(aggression - 1), "exit max")
