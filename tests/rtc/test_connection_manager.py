import asyncio
import contextlib
import itertools
import logging
import sys
import time
import uuid
from typing import AsyncIterator, Iterator

import aiortc
import av
import getstream_rtc
import numpy as np
import pytest

from getstream import AsyncStream
from getstream.models import CallRequest, FullUserResponse, UserRequest
from getstream.video import rtc
from getstream.video.rtc import AudioStreamTrack, CallingState, PcmData
from getstream.video.rtc.connection_manager import ConnectionManager
from getstream.video.rtc.pb.stream.video.sfu.models import models_pb2
from getstream.video.rtc.tracks import SubscriptionConfig, TrackSubscriptionConfig
from tests.rtc.video_source import FrameSource, TimedFrameSource, frame_number

SAMPLE_RATE = 48000
VIDEO_WIDTH = 320
VIDEO_HEIGHT = 240
VIDEO_FPS = 15


@pytest.fixture
def client() -> AsyncStream:
    return AsyncStream(timeout=10.0)


@pytest.fixture
def call_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture
async def connection(
    client: AsyncStream, call_id: str, call_users: list[FullUserResponse]
) -> AsyncIterator[ConnectionManager]:
    call = client.video.call("default", call_id)
    async with await rtc.join(call, call_users[0].id) as connection:
        yield connection


@pytest.fixture
async def peer_call(
    client: AsyncStream, call_id: str
) -> AsyncIterator[getstream_rtc.Call]:
    call = getstream_rtc.Client(client.api_key, client.api_secret).call(
        "default", call_id
    )
    yield call
    await call.leave()


@pytest.fixture
def tone() -> np.ndarray:
    t = np.arange(SAMPLE_RATE) / SAMPLE_RATE
    return (np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16)


@pytest.fixture
async def peer_video(
    client: AsyncStream,
    call_id: str,
    call_users: list[FullUserResponse],
    peer_call: getstream_rtc.Call,
) -> AsyncIterator[None]:
    """The second user publishes VP9 video before the test joins."""
    call = client.video.call("default", call_id)
    await call.get_or_create(data=CallRequest(created_by_id=call_users[0].id))
    await peer_call.join(call_users[1].id, create=False)
    video = getstream_rtc.LocalVideoTrack.vp9()
    await peer_call.publish_video(video)
    frame = np.full(VIDEO_WIDTH * VIDEO_HEIGHT * 3 // 2, 128, dtype=np.uint8)

    async def write_forever() -> None:
        for number in itertools.count():
            await video.write_i420_at(
                frame, VIDEO_WIDTH, VIDEO_HEIGHT, number / VIDEO_FPS
            )
            await asyncio.sleep(1 / VIDEO_FPS)

    task = asyncio.create_task(write_forever())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class TestConnectionManager:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_leave_twice_does_not_hang(self, client: AsyncStream) -> None:
        """Integration test: join a real call and leave twice without hanging."""
        call_id = str(uuid.uuid4())
        call = client.video.call("default", call_id)

        async with await rtc.join(call, "test-user") as connection:
            assert connection.connection_state == CallingState.JOINED

            await asyncio.sleep(2)

            await asyncio.wait_for(connection.leave(), timeout=10.0)
            assert connection.connection_state == CallingState.LEFT

            # Second leave must not hang
            await asyncio.wait_for(connection.leave(), timeout=10.0)
            assert connection.connection_state == CallingState.LEFT

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_token_only_client_can_join_call(self, client: AsyncStream) -> None:
        """A token-only AsyncStream can join a call created by a secret-holding client."""
        call_id = str(uuid.uuid4())
        user_id = f"test-user-{uuid.uuid4()}"
        call_cid = f"default:{call_id}"

        await client.upsert_users(UserRequest(id=user_id))
        try:
            server_call = client.video.call("default", call_id)
            await server_call.get_or_create(
                data=CallRequest(created_by_id="test-admin")
            )

            user_token = client.create_call_token(user_id, call_cids=[call_cid])

            async with AsyncStream(
                api_key=client.api_key,
                token=user_token,
                base_url=client.base_url,
                timeout=10.0,
            ) as token_client:
                assert token_client.has_api_secret is False

                token_call = token_client.video.call("default", call_id)

                async with await rtc.join(token_call, user_id) as connection:
                    assert connection.connection_state == CallingState.JOINED
                    await asyncio.sleep(2)
                    await asyncio.wait_for(connection.leave(), timeout=10.0)
                    assert connection.connection_state == CallingState.LEFT
        finally:
            try:
                await client.delete_users(
                    user_ids=[user_id],
                    user="hard",
                    conversations="hard",
                    messages="hard",
                )
            except Exception:
                pass


@pytest.mark.integration
class TestConnectionManagerEvents:
    async def test_participant_joined(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
    ) -> None:
        events: asyncio.Queue[getstream_rtc.ParticipantJoined] = asyncio.Queue()
        connection.on("participant_joined", events.put_nowait)

        await peer_call.join(call_users[1].id)

        event = await asyncio.wait_for(events.get(), timeout=10)
        assert event.participant.user_id == call_users[1].id

    async def test_track_added(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
        tone: np.ndarray,
    ) -> None:
        tracks: asyncio.Queue[getstream_rtc.RemoteTrack] = asyncio.Queue()
        connection.on("track_added", tracks.put_nowait)
        await peer_call.join(call_users[1].id)
        audio = getstream_rtc.LocalAudioTrack()
        await peer_call.publish_audio(audio)

        await audio.write_pcm(tone, SAMPLE_RATE, 1)

        track = await asyncio.wait_for(tracks.get(), timeout=10)
        assert track.participant.user_id == call_users[1].id
        assert track.track_type == getstream_rtc.TrackType.AUDIO

    async def test_audio(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
        tone: np.ndarray,
    ) -> None:
        frames: asyncio.Queue[PcmData] = asyncio.Queue()
        connection.on("audio", frames.put_nowait)
        await peer_call.join(call_users[1].id)
        audio = getstream_rtc.LocalAudioTrack()
        await peer_call.publish_audio(audio)

        await audio.write_pcm(tone, SAMPLE_RATE, 1)

        while True:
            pcm = await asyncio.wait_for(frames.get(), timeout=10)
            if np.abs(pcm.samples).max() > 1000:
                break
        following = await asyncio.wait_for(frames.get(), timeout=10)
        assert pcm.participant.user_id == call_users[1].id
        assert pcm.sample_rate == SAMPLE_RATE
        assert pcm.time_base == 1 / SAMPLE_RATE
        assert (following.pts - pcm.pts) % 2**32 == len(pcm.samples)

    async def test_participants_state(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
    ) -> None:
        lists: asyncio.Queue[list[getstream_rtc.RemoteParticipant]] = asyncio.Queue()
        # The subscription keeps the weakly referenced handler alive.
        subscription = connection.participants_state.map(lists.put_nowait)

        user_ids = {p.user_id for p in await lists.get()}
        assert call_users[0].id in user_ids

        await peer_call.join(call_users[1].id)
        while call_users[1].id not in user_ids:
            user_ids = {p.user_id for p in await asyncio.wait_for(lists.get(), 10)}
        await peer_call.leave()
        while call_users[1].id in user_ids:
            user_ids = {p.user_id for p in await asyncio.wait_for(lists.get(), 10)}
        subscription.unsubscribe()

    async def test_failing_handler_does_not_stop_the_events(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
    ) -> None:
        left: asyncio.Queue[getstream_rtc.ParticipantLeft] = asyncio.Queue()

        def fail(event: getstream_rtc.ParticipantJoined) -> None:
            raise RuntimeError("handler failed")

        connection.on("participant_joined", fail)
        connection.on("participant_left", left.put_nowait)

        await peer_call.join(call_users[1].id)
        await peer_call.leave()

        event = await asyncio.wait_for(left.get(), timeout=10)
        assert event.participant.user_id == call_users[1].id

    async def test_failing_state_handler_does_not_stop_wait(
        self, client: AsyncStream, call_id: str, call_users: list[FullUserResponse]
    ) -> None:
        def fail(change: dict[str, CallingState]) -> None:
            raise RuntimeError("handler failed")

        call = client.video.call("default", call_id)
        connection = await rtc.join(call, call_users[0].id)
        connection.on("connection.state_changed", fail)

        async with connection:
            await call.end()
            await asyncio.wait_for(connection.wait(), timeout=10)

    async def test_cancelled_connect_leaves_the_call(
        self, client: AsyncStream, call_id: str, call_users: list[FullUserResponse]
    ) -> None:
        config = SubscriptionConfig(
            default=TrackSubscriptionConfig(track_types=[models_pb2.TRACK_TYPE_AUDIO])
        )
        call = client.video.call("default", call_id)
        connection = await rtc.join(call, call_users[0].id, subscription_config=config)
        connect = asyncio.create_task(connection.connect())

        def cancel_after_join(
            participants: list[getstream_rtc.RemoteParticipant],
        ) -> None:
            # Called while connect() fills the list, after the SDK join.
            if participants:
                connect.cancel()

        subscription = connection.participants_state.map(cancel_after_join)
        with pytest.raises(asyncio.CancelledError):
            await connect
        subscription.unsubscribe()

        assert connection.connection_state == CallingState.LEFT

    async def test_wait_returns_after_a_failed_connect(
        self, client: AsyncStream, call_id: str, call_users: list[FullUserResponse]
    ) -> None:
        wrong_client = AsyncStream(api_key=client.api_key, api_secret="x" * 32)
        call = wrong_client.video.call("default", call_id)
        connection = await rtc.join(call, call_users[0].id)
        with pytest.raises(getstream_rtc.CoordinatorError):
            await connection.connect()

        await asyncio.wait_for(connection.wait(), timeout=10)

    async def test_unknown_track_type_in_subscription_config_is_ignored(
        self, client: AsyncStream, call_id: str, call_users: list[FullUserResponse]
    ) -> None:
        config = SubscriptionConfig(
            default=TrackSubscriptionConfig(
                track_types=[
                    models_pb2.TRACK_TYPE_UNSPECIFIED,
                    models_pb2.TRACK_TYPE_AUDIO,
                ]
            )
        )
        call = client.video.call("default", call_id)

        async with await rtc.join(
            call, call_users[0].id, subscription_config=config
        ) as connection:
            assert connection.connection_state == CallingState.JOINED

    async def test_wait_returns_when_call_ends(
        self, client: AsyncStream, connection: ConnectionManager, call_id: str
    ) -> None:
        await client.video.call("default", call_id).end()

        await asyncio.wait_for(connection.wait(), timeout=10)

    async def test_connection_state_changed(
        self, client: AsyncStream, call_id: str, call_users: list[FullUserResponse]
    ) -> None:
        changes: list[dict[str, CallingState]] = []
        call = client.video.call("default", call_id)
        connection = await rtc.join(call, call_users[0].id)
        connection.on("connection.state_changed", changes.append)

        async with connection:
            pass

        assert changes == [
            {"old": CallingState.IDLE, "new": CallingState.JOINING},
            {"old": CallingState.JOINING, "new": CallingState.JOINED},
            {"old": CallingState.JOINED, "new": CallingState.LEFT},
        ]

    async def test_call_ended_is_emitted_once_when_call_ends(
        self, client: AsyncStream, connection: ConnectionManager, call_id: str
    ) -> None:
        ended: list[getstream_rtc.CallEnded] = []
        connection.on("call_ended", ended.append)

        await client.video.call("default", call_id).end()
        await asyncio.wait_for(connection.wait(), timeout=10)
        await connection.leave()

        assert len(ended) == 1
        assert isinstance(ended[0], getstream_rtc.CallEnded)


@pytest.fixture
def overflowing_samples() -> np.ndarray:
    return np.zeros(SAMPLE_RATE * 61, dtype=np.int16)


@pytest.fixture
def long_switch_interval() -> Iterator[None]:
    # A busy Python thread then keeps the GIL for up to one second.
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1.0)
    yield
    sys.setswitchinterval(interval)


@pytest.fixture
async def overflow_handler_waits_for_the_loop() -> AsyncIterator[None]:
    """A `getstream` handler that runs a coroutine on the test's event loop
    for each audio overflow record."""
    loop = asyncio.get_running_loop()

    class WaitForLoop(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage() == "stream.rtc.audio.pcm_queue_overflow":
                asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result()

    logger = logging.getLogger("getstream")
    handler = WaitForLoop()
    logger.addHandler(handler)
    yield
    logger.removeHandler(handler)


@pytest.mark.integration
class TestConnectionManagerLogging:
    async def test_connect_does_not_block_the_loop_while_records_are_delivered(
        self,
        client: AsyncStream,
        call_id: str,
        call_users: list[FullUserResponse],
        caplog: pytest.LogCaptureFixture,
        overflow_handler_waits_for_the_loop: None,
        overflowing_samples: np.ndarray,
        long_switch_interval: None,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="getstream")
        getstream_rtc.configure_logging(logging.getLogger("getstream"), logging.DEBUG)
        call = client.video.call("default", call_id)
        connection = await rtc.join(call, call_users[0].id)
        track = getstream_rtc.LocalAudioTrack()
        write = track.write_pcm(overflowing_samples, SAMPLE_RATE, 1)
        started = time.time()
        # Holds the GIL, so the overflow record is still queued when connect()
        # configures the logging.
        while time.time() - started < 0.3:
            pass

        async with connection:
            pass

        with pytest.raises(getstream_rtc.RtcError):
            await write
        # The handler of `overflow_handler_waits_for_the_loop` needs the loop.
        await asyncio.to_thread(getstream_rtc.logging._flush)
        assert "stream.rtc.audio.pcm_queue_overflow" in caplog.messages

    async def test_sdk_logs_reach_python_logging(
        self,
        client: AsyncStream,
        call_id: str,
        call_users: list[FullUserResponse],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Stops the forwarding that the autouse fixture set up.
        getstream_rtc.configure_logging(None, logging.NOTSET)
        caplog.set_level(logging.DEBUG, logger="getstream")

        call = client.video.call("default", call_id)
        async with await rtc.join(call, call_users[0].id):
            pass
        getstream_rtc.logging._flush()

        assert any(
            record.name.startswith("getstream.rtc.") for record in caplog.records
        )


@pytest.fixture
async def agent_audio(
    connection: ConnectionManager,
    peer_call: getstream_rtc.Call,
    call_users: list[FullUserResponse],
) -> AsyncIterator[tuple[AudioStreamTrack, getstream_rtc.TrackStream]]:
    """The agent publishes an AudioStreamTrack; the peer receives audio."""
    tracks = peer_call.tracks()
    await peer_call.join(call_users[1].id)
    await peer_call.update_subscriptions(
        getstream_rtc.SubscriptionConfig(
            default=getstream_rtc.TrackSubscriptionConfig(
                track_types=[getstream_rtc.TrackType.AUDIO]
            )
        )
    )
    audio = AudioStreamTrack()
    await connection.add_tracks(audio=audio)
    yield audio, tracks


async def next_loud_frame(track: getstream_rtc.RemoteTrack) -> getstream_rtc.PcmFrame:
    while True:
        frame = await track.next_pcm()
        if np.abs(frame.samples).max() > 1000:
            return frame


async def next_silent_frame(track: getstream_rtc.RemoteTrack) -> getstream_rtc.PcmFrame:
    while True:
        frame = await track.next_pcm()
        if np.abs(frame.samples).max() < 100:
            return frame


async def next_frame_of_size(
    frames: getstream_rtc.VideoFrameStream, size: tuple[int, int]
) -> getstream_rtc.VideoFrame:
    async for frame in frames:
        if (frame.width, frame.height) == size:
            return frame
    raise AssertionError(f"the stream ended before a {size} frame")


async def frames_until_idle(
    frames: getstream_rtc.VideoFrameStream,
) -> list[getstream_rtc.VideoFrame]:
    """The frames until no frame comes for 2 s."""
    received = [await asyncio.wait_for(anext(frames), timeout=10)]
    while True:
        try:
            received.append(await asyncio.wait_for(anext(frames), timeout=2))
        except (asyncio.TimeoutError, StopAsyncIteration):
            return received


async def next_error_record(
    caplog: pytest.LogCaptureFixture, logger: str
) -> logging.LogRecord:
    while True:
        for record in caplog.records:
            if record.name == logger and record.levelno == logging.ERROR:
                return record
        await asyncio.sleep(0.01)


@pytest.fixture
def float_audio() -> aiortc.MediaStreamTrack:
    """An aiortc audio track that gives silent 20 ms `fltp` frames."""

    class FloatAudio(aiortc.MediaStreamTrack):
        kind = "audio"

        async def recv(self) -> av.AudioFrame:
            await asyncio.sleep(0.02)
            frame = av.AudioFrame.from_ndarray(
                np.zeros((1, SAMPLE_RATE // 50), dtype=np.float32),
                format="fltp",
                layout="mono",
            )
            frame.sample_rate = SAMPLE_RATE
            return frame

    return FloatAudio()


class IdleAudio(aiortc.MediaStreamTrack):
    """An aiortc audio track that gives no frames. `read_stopped` is set when a
    `recv()` stops waiting."""

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self.read_stopped = asyncio.Event()

    async def recv(self) -> av.AudioFrame:
        try:
            return await asyncio.get_running_loop().create_future()
        finally:
            self.read_stopped.set()


@pytest.fixture
def idle_audio() -> IdleAudio:
    return IdleAudio()


class EndingAudio(aiortc.MediaStreamTrack):
    """An aiortc audio track that gives no frames and ends when `end` is set.
    `ended` is set when `recv()` raises."""

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self.end = asyncio.Event()
        self.ended = asyncio.Event()

    async def recv(self) -> av.AudioFrame:
        await self.end.wait()
        self.ended.set()
        raise aiortc.mediastreams.MediaStreamError


@pytest.fixture
def ending_audio() -> EndingAudio:
    return EndingAudio()


@pytest.fixture
async def peer_video_tracks(
    peer_call: getstream_rtc.Call, call_users: list[FullUserResponse]
) -> getstream_rtc.TrackStream:
    """The peer joins and subscribes to video."""
    tracks = peer_call.tracks()
    await peer_call.join(call_users[1].id)
    await peer_call.update_subscriptions(
        getstream_rtc.SubscriptionConfig(
            default=getstream_rtc.TrackSubscriptionConfig(
                track_types=[getstream_rtc.TrackType.VIDEO]
            )
        )
    )
    return tracks


@pytest.mark.integration
class TestConnectionManagerPublishing:
    async def test_add_tracks_publishes_audio(
        self,
        agent_audio: tuple[AudioStreamTrack, getstream_rtc.TrackStream],
        call_users: list[FullUserResponse],
        tone: np.ndarray,
    ) -> None:
        audio, tracks = agent_audio
        pcm = PcmData(samples=tone, sample_rate=SAMPLE_RATE, format="s16", channels=1)

        for _ in range(5):
            await audio.write(pcm)

        track = await asyncio.wait_for(anext(tracks), timeout=15)
        assert track.participant.user_id == call_users[0].id
        await asyncio.wait_for(next_loud_frame(track), timeout=10)

    async def test_flush_drops_the_queued_audio(
        self,
        agent_audio: tuple[AudioStreamTrack, getstream_rtc.TrackStream],
        tone: np.ndarray,
    ) -> None:
        audio, tracks = agent_audio
        pcm = PcmData(samples=tone, sample_rate=SAMPLE_RATE, format="s16", channels=1)
        for _ in range(20):
            await audio.write(pcm)
        track = await asyncio.wait_for(anext(tracks), timeout=15)
        await asyncio.wait_for(next_loud_frame(track), timeout=10)

        await audio.flush()

        # Without the flush, the tone would play for about 20 s.
        await asyncio.wait_for(next_silent_frame(track), timeout=5)

    async def test_audio_added_while_audio_is_published_replaces_it(
        self,
        agent_audio: tuple[AudioStreamTrack, getstream_rtc.TrackStream],
        connection: ConnectionManager,
        tone: np.ndarray,
    ) -> None:
        audio, tracks = agent_audio
        pcm = PcmData(samples=tone, sample_rate=SAMPLE_RATE, format="s16", channels=1)
        await audio.write(pcm)
        track = await asyncio.wait_for(anext(tracks), timeout=15)
        await asyncio.wait_for(next_loud_frame(track), timeout=10)
        await asyncio.wait_for(next_silent_frame(track), timeout=10)

        second = AudioStreamTrack()
        await connection.add_tracks(audio=second)
        await second.write(pcm)

        await asyncio.wait_for(next_loud_frame(track), timeout=10)

    async def test_audio_added_while_the_ended_audio_stops_is_published(
        self, connection: ConnectionManager, ending_audio: EndingAudio
    ) -> None:
        await connection.add_tracks(audio=ending_audio)
        ending_audio.end.set()
        # The forwarding of the ended track now waits for the SDK stop.
        await ending_audio.ended.wait()

        await connection.add_tracks(audio=AudioStreamTrack())

    async def test_failed_forwarding_is_logged(
        self,
        connection: ConnectionManager,
        float_audio: aiortc.MediaStreamTrack,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The SDK takes only s16 samples.
        await connection.add_tracks(audio=float_audio)

        record = await asyncio.wait_for(
            next_error_record(caplog, "getstream.video.rtc.connection_manager"),
            timeout=5,
        )
        assert record.exc_info is not None
        assert record.exc_info[0] is TypeError

    async def test_cancelled_leave_stops_the_forwarding(
        self, connection: ConnectionManager, idle_audio: IdleAudio
    ) -> None:
        await connection.add_tracks(audio=idle_audio)
        leave = asyncio.create_task(connection.leave())
        # The forwarder starts to read, and leave() waits for the SDK leave.
        await asyncio.sleep(0)

        leave.cancel()

        with pytest.raises(asyncio.CancelledError):
            await leave
        await asyncio.wait_for(idle_audio.read_stopped.wait(), timeout=5)


@pytest.mark.integration
class TestConnectionManagerVideoPublishing:
    async def test_video_keeps_the_first_size(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
    ) -> None:
        tracks = peer_call.tracks()
        await peer_call.join(call_users[1].id)
        await peer_call.update_subscriptions(
            getstream_rtc.SubscriptionConfig(
                default=getstream_rtc.TrackSubscriptionConfig(
                    track_types=[getstream_rtc.TrackType.VIDEO]
                )
            )
        )
        # 4 s at the first size, then a size that the SDK encoder rejects
        # unless the forwarder scales it.
        source = FrameSource([(320, 240)] * 60 + [(640, 480)] * 300)
        await connection.add_tracks(video=source)

        track = await asyncio.wait_for(anext(tracks), timeout=15)
        assert track.participant.user_id == call_users[0].id
        frames = track.video_frames()
        # 90 received frames end well after the size change.
        for _ in range(90):
            frame = await asyncio.wait_for(anext(frames), timeout=10)
        assert (frame.width, frame.height) == (320, 240)

    async def test_stopped_video_track_is_unpublished(
        self,
        connection: ConnectionManager,
        peer_call: getstream_rtc.Call,
        call_users: list[FullUserResponse],
    ) -> None:
        events = peer_call.sfu_events()
        await peer_call.join(call_users[1].id)
        source = FrameSource([(320, 240)] * 300)
        await connection.add_tracks(video=source)
        async for event in events:
            if (
                isinstance(event, getstream_rtc.TrackPublished)
                and event.user_id == call_users[0].id
            ):
                break

        source.stop()

        async for event in events:
            if (
                isinstance(event, getstream_rtc.TrackUnpublished)
                and event.user_id == call_users[0].id
            ):
                break
        assert event.track_type == getstream_rtc.TrackType.VIDEO

    async def test_video_added_after_stop_replaces_the_stopped_video(
        self,
        connection: ConnectionManager,
        peer_video_tracks: getstream_rtc.TrackStream,
    ) -> None:
        first = FrameSource([(320, 240)] * 300)
        await connection.add_tracks(video=first)
        track = await asyncio.wait_for(anext(peer_video_tracks), timeout=15)
        frames = track.video_frames()
        await asyncio.wait_for(anext(frames), timeout=10)

        first.stop()
        await connection.add_tracks(video=FrameSource([(640, 480)] * 300))

        await asyncio.wait_for(next_frame_of_size(frames, (640, 480)), timeout=15)

    async def test_video_added_while_video_is_published_replaces_it(
        self,
        connection: ConnectionManager,
        peer_video_tracks: getstream_rtc.TrackStream,
    ) -> None:
        await connection.add_tracks(video=FrameSource([(320, 240)] * 300))
        track = await asyncio.wait_for(anext(peer_video_tracks), timeout=15)
        frames = track.video_frames()
        await asyncio.wait_for(anext(frames), timeout=10)

        await connection.add_tracks(video=FrameSource([(640, 480)] * 300))

        await asyncio.wait_for(next_frame_of_size(frames, (640, 480)), timeout=15)

    async def test_rtp_timestamps_follow_the_frame_times(
        self,
        connection: ConnectionManager,
        peer_video_tracks: getstream_rtc.TrackStream,
    ) -> None:
        # 2 s at 10 fps, then 2 s at 5 fps.
        pts_values = [i * 9000 for i in range(20)] + [
            180000 + i * 18000 for i in range(1, 11)
        ]
        await connection.add_tracks(video=TimedFrameSource(pts_values))
        track = await asyncio.wait_for(anext(peer_video_tracks), timeout=15)

        received = await frames_until_idle(track.video_frames())

        first = received[0]
        for frame in received:
            offset = (frame.rtp_timestamp - first.rtp_timestamp) % 2**32
            sent = pts_values[frame_number(frame)] - pts_values[frame_number(first)]
            # ±1 for rounding.
            assert abs(offset - sent) <= 1
        # The received frames include frames at 5 fps.
        assert frame_number(received[-1]) > 20


@pytest.mark.integration
class TestConnectionManagerSubscriptions:
    async def test_default_rule_subscribes_to_video(
        self,
        client: AsyncStream,
        call_id: str,
        call_users: list[FullUserResponse],
        peer_video: None,
    ) -> None:
        config = SubscriptionConfig(
            default=TrackSubscriptionConfig(track_types=[models_pb2.TRACK_TYPE_VIDEO])
        )
        tracks: asyncio.Queue[getstream_rtc.RemoteTrack] = asyncio.Queue()
        call = client.video.call("default", call_id)
        connection = await rtc.join(
            call, call_users[0].id, create=False, subscription_config=config
        )
        connection.on("track_added", tracks.put_nowait)

        async with connection:
            track = await asyncio.wait_for(tracks.get(), timeout=15)

        assert track.track_type == getstream_rtc.TrackType.VIDEO
        assert track.participant.user_id == call_users[1].id

    async def test_role_rule_subscribes_to_video(
        self,
        client: AsyncStream,
        call_id: str,
        call_users: list[FullUserResponse],
        peer_video: None,
    ) -> None:
        config = SubscriptionConfig(
            role_filters={
                "user": TrackSubscriptionConfig(
                    track_types=[models_pb2.TRACK_TYPE_VIDEO]
                )
            }
        )
        tracks: asyncio.Queue[getstream_rtc.RemoteTrack] = asyncio.Queue()
        call = client.video.call("default", call_id)
        connection = await rtc.join(
            call, call_users[0].id, create=False, subscription_config=config
        )
        connection.on("track_added", tracks.put_nowait)

        async with connection:
            track = await asyncio.wait_for(tracks.get(), timeout=15)

        assert track.track_type == getstream_rtc.TrackType.VIDEO
