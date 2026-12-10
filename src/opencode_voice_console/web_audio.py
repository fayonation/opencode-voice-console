"""Opt-in CPU audio adapter. Imported safely; models load only with --audio.

Browser sends 16 kHz float32 frames to the same-origin HTTP endpoint. Models
and weights remain local, and audio is never sent to an inference provider.
"""
from __future__ import annotations

import io
import threading
import wave
from pathlib import Path


class LocalAudio:
    def __init__(self):
        import os
        # This workstation's inherited HF paths may point to an unmounted disk.
        # Resolve the canonical local cache before importing Hub consumers.
        cache = Path.home() / 'Models/store/huggingface'
        if cache.is_dir():
            os.environ['HF_HOME'] = str(cache)
            os.environ['HF_HUB_CACHE'] = str(cache / 'hub')
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
        import numpy as np
        import nano_parakeet
        from kokoro import KPipeline
        from speech_to_speech.VAD.smart_turn import SmartTurnAnalyzer
        self.np = np
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.output_lock = threading.Lock()
        self.asr = nano_parakeet.from_pretrained(model_name='nvidia/parakeet-tdt-0.6b-v3', device='cpu')
        self.tts = KPipeline(lang_code='b', device='cpu')
        self.us_tts = KPipeline(lang_code='a', model=self.tts.model, device='cpu')
        from huggingface_hub import snapshot_download
        snapshot = Path(snapshot_download('hexgrad/Kokoro-82M', local_files_only=True))
        self.voice_files = {p.stem: p for p in (snapshot / 'voices').glob('*.pt')}

        cached = list((Path.home() / '.cache/huggingface/hub/models--pipecat-ai--smart-turn-v3').glob('snapshots/*/smart-turn-v3.2-cpu.onnx'))
        if not cached:
            raise RuntimeError('Cached Smart Turn CPU model not found; no download attempted.')
        self.turn = SmartTurnAnalyzer(model_path=str(cached[0]), cpu_count=1)
        import torch
        vad_cache = Path.home() / '.cache/torch/hub/snakers4_silero-vad_master'
        self.vad, _ = torch.hub.load(str(vad_cache), 'silero_vad', source='local')
        self.torch = torch

    def voices(self):
        languages = {'a': 'American English', 'b': 'British English', 'e': 'Spanish',
                     'f': 'French', 'h': 'Hindi', 'i': 'Italian', 'j': 'Japanese',
                     'p': 'Portuguese', 'z': 'Mandarin'}
        return [{'id': name, 'language': languages.get(name[0], name[0]),
                 'english': name[0] in 'ab'} for name in sorted(self.voice_files)]

    def _has_speech(self, audio) -> bool:
        # Called under the audio lock: independent clips must not share VAD state.
        self.vad.reset_states()
        consecutive = 0
        with self.torch.inference_mode():
            for offset in range(0, len(audio) - 511, 512):
                probability = float(self.vad(self.torch.from_numpy(audio[offset:offset + 512]), 16000))
                consecutive = consecutive + 512 if probability >= .6 else 0
                if consecutive >= 2560:
                    return True
        return False

    def has_speech(self, pcm: bytes) -> bool:
        if len(pcm) % 4 or len(pcm) > 16000 * 4:
            raise ValueError('Expected at most one second of float32 audio.')
        audio = self.np.frombuffer(pcm, dtype='<f4').copy()
        if not self.np.isfinite(audio).all():
            raise ValueError('Invalid audio samples.')
        with self.lock:
            return self._has_speech(audio)

    def transcribe(self, pcm: bytes, final: bool) -> dict:
        if len(pcm) % 4 or len(pcm) > 16000 * 4 * 60:
            raise ValueError('Expected at most 60 seconds of mono 16 kHz float32 audio.')
        audio = self.np.frombuffer(pcm, dtype='<f4').copy()
        if not self.np.isfinite(audio).all():
            raise ValueError('Invalid audio samples.')
        with self.lock:
            if not self._has_speech(audio):
                return {'complete': True, 'text': ''}
            complete = final or self.turn.predict(audio, sample_rate=16000).complete
            return {'complete': bool(complete), 'text': self.asr.transcribe(audio) if complete else ''}

    def cancel(self):
        self.cancelled.set()

    def speech(self, text: str, speed: float, voice: str = 'bm_george') -> bytes:
        chunks = []
        with self.output_lock:
            self.cancelled.clear()
            if voice not in self.voice_files:
                raise ValueError('Unknown local Kokoro voice.')
            # Non-English embeddings can be auditioned with English phonemes;
            # label this explicitly rather than pretending native-language support.
            pipeline = self.us_tts if voice.startswith('a') else self.tts
            for _, _, audio in pipeline(text, voice=str(self.voice_files[voice]), speed=max(.8, min(1.3, speed))):
                if self.cancelled.is_set():
                    return b''
                chunks.append(audio.numpy() if hasattr(audio, 'numpy') else audio)
        pcm = self.np.concatenate(chunks) if chunks else self.np.zeros(0)
        data = io.BytesIO()
        with wave.open(data, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(24000)
            wav.writeframes((self.np.clip(pcm, -1, 1) * 32767).astype('<i2').tobytes())
        return data.getvalue()
