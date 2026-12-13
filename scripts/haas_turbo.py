"""Single-utterance FastConformer and block-recurrent TDT execution for Haas Redux."""

import torch
from haas import BLANK


class Turbo:
    buckets = (64, 144, 256, 384)
    unroll = 8

    @torch.inference_mode()
    def __init__(self, model):
        self.model = model
        self.stream = torch.cuda.Stream(device=model.device)
        self.stream.wait_stream(torch.cuda.current_stream(model.device))
        with torch.cuda.stream(self.stream):
            self.x = torch.zeros((1, self.buckets[-1], 1024), dtype=model.dtype, device=model.device)
            self.audio = torch.zeros((self.buckets[-1], 640), dtype=torch.float32, device=model.device)
            self.length = torch.ones(1, dtype=torch.long, device=model.device)
            self.time = torch.zeros_like(self.length)
            self.count = torch.zeros_like(self.length)
            self.initial = model.predict(torch.full_like(self.length, BLANK))
            self.pred = self.initial[0].clone()
            self.state = [(h.clone(), m.clone()) for h, m in self.initial[1]]
            self.encoders = {size: self._encoder(size) for size in self.buckets}
            self.decode = self._capture(self._advance)
            self.transcribe([torch.zeros(16000)])
        self.stream.synchronize()

    def _capture(self, operation):
        for _ in range(2):
            operation()
        graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(graph, stream=self.stream):
            operation()
        return graph

    def _encoder(self, frames):
        def encode():
            encoded, _ = self.model.encode(self.x[:, :frames], self.length)
            self.audio[:frames].copy_(encoded[0])

        return self._capture(encode)

    def _reset(self):
        self.time.zero_()
        self.count.zero_()
        self._store_state(*self.initial)

    def _store_state(self, pred, state):
        self.pred.copy_(pred)
        for (h, m), (next_h, next_m) in zip(self.state, state):
            h.copy_(next_h)
            m.copy_(next_m)

    def _advance(self):
        t, count, pred, state = self.time, self.count, self.pred, self.state
        tokens = []
        for _ in range(self.unroll):
            audio = self.audio.index_select(0, torch.minimum(t, self.length - 1))
            logits = self.model.joint(audio, pred)
            word = torch.where(t < self.length, logits[:, :BLANK + 1].argmax(-1), BLANK)
            tokens.append(word)
            emit = word.ne(BLANK)
            duration = logits[:, BLANK + 1:].argmax(-1)
            count = count + emit.long()
            duration = torch.where(emit & (count < 10), duration, duration.clamp_min(1))
            count = torch.where(duration > 0, 0, count)
            t = t + duration
            next_pred, next_state = self.model.predict(word, state)
            pred = torch.where(emit[:, None], next_pred, pred)
            state = [(torch.where(emit[:, None, None], a, c), torch.where(emit[:, None, None, None], b, d))
                     for (a, b), (c, d) in zip(next_state, state)]
        self.time.copy_(t)
        self.count.copy_(count)
        self._store_state(pred, state)
        self.result = torch.cat([t, *tokens])

    @torch.inference_mode()
    def transcribe(self, waves, *, cancelled=None):
        if len(waves) != 1:
            return self.model.transcribe(waves)
        length = (max(480, len(waves[0])) // 160 + 7) // 8
        if length > self.buckets[-1]:
            return self.model.transcribe(waves)
        size = next(n for n in self.buckets if n >= length)
        with torch.cuda.stream(self.stream):
            x, lengths = self.model.frontend(waves)
            self.x[:, :length].copy_(x[:, :length])
            self.x[:, length:size].zero_()
            self.length.copy_(lengths)
            self.encoders[size].replay()
            self._reset()
            tokens = []
            for _ in range(0, 10 * length, self.unroll):
                if cancelled is not None and cancelled():
                    return [""]
                self.decode.replay()
                t, *ids = self.result.tolist()
                tokens.extend(i for i in ids if i != BLANK)
                if t >= length:
                    return [self.model.tokenizer.decode(tokens)]
            raise RuntimeError("Haas TDT exceeded the maximum symbols per frame")
