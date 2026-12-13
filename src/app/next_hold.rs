use super::*;

pub(super) struct NextHold {
    pub(super) press: hook::HotkeyPress,
    recorder: Option<Recorder>,
    target: paste::PasteTarget,
    started: Instant,
    rate: u32,
    samples: Vec<f32>,
    scratch: Vec<f32>,
}

impl NextHold {
    fn drain(&mut self, stop: bool) -> Result<(), String> {
        let Some(recorder) = &self.recorder else {
            return Ok(());
        };
        recorder.drain_into(&mut self.scratch);
        if let Some(error) = recorder.take_error() {
            return Err(error);
        }
        if self.samples.len().saturating_add(self.scratch.len())
            > MAX_RECORDING_PCM_BYTES / std::mem::size_of::<f32>()
        {
            return Err(PCM_LIMIT_MESSAGE.into());
        }
        overlay::push_level(&self.scratch);
        self.samples.append(&mut self.scratch);
        if stop {
            self.recorder = None;
        }
        Ok(())
    }

    pub(super) fn attach(self, session: &mut Session) -> Result<(), String> {
        if Some(self.target) != session.paste_target {
            return Err("入力先が変わったため、続けて録音した音声の入力を中止しました".into());
        }
        session.started_at = self.started;
        session.sample_rate = self.rate;
        session.segmenter = segment::Segmenter::new(self.rate);
        session.recorder = self.recorder;
        session
            .feed_segmenter(&self.samples)
            .then_some(())
            .ok_or_else(|| PCM_LIMIT_MESSAGE.into())
    }
}

impl App {
    pub(super) fn capturing_next(&self) -> bool {
        self.next_hold
            .as_ref()
            .is_some_and(|next| next.recorder.is_some())
    }

    pub(super) fn begin_next_hold(&mut self, press: hook::HotkeyPress) {
        if self.next_hold.is_some()
            || self.quit_started.is_some()
            || !press.is_current()
            || self.state.is_recording()
            || self.start_requested
        {
            return;
        }
        let opened = paste::capture_target().and_then(|target| {
            sound::stop();
            self.start_recorder().map(|recorder| (target, recorder))
        });
        let (target, recorder) = match opened {
            Ok(opened) => opened,
            Err(message) => {
                self.show_overlay(OverlayKind::Error { message });
                return;
            }
        };
        let started = Instant::now();
        self.next_hold = Some(NextHold {
            press,
            target,
            started,
            rate: recorder.sample_rate,
            recorder: Some(recorder),
            samples: Vec::new(),
            scratch: Vec::new(),
        });
        self.transient_until = None;
        overlay::clear_caption();
        overlay::show(Mode::Recording {
            started,
            preparing: false,
        });
        self.sync_mirror();
    }

    pub(super) fn discard_next_hold(&mut self) {
        self.next_hold = None;
        if matches!(self.state, State::Idle) {
            overlay::hide();
        } else {
            self.show_overlay(OverlayKind::Recognizing);
        }
        self.sync_mirror();
    }

    pub(super) fn drain_next_hold(&mut self, release: bool) {
        let Some(next) = &mut self.next_hold else {
            return;
        };
        if !next.press.is_current() {
            self.discard_next_hold();
            return;
        }
        if next.recorder.is_none() {
            return;
        }
        let stop = release
            || next.started.elapsed()
                >= Duration::from_secs(u64::from(self.cfg.max_recording_minutes) * 60);
        if let Err(message) = next.drain(stop) {
            self.discard_next_hold();
            self.show_overlay(OverlayKind::Error { message });
        } else if stop {
            if let Some(pending) = self.pending_paste.as_mut() {
                pending.deadline = pending
                    .deadline
                    .max(Instant::now() + Duration::from_millis(250));
            }
            self.show_overlay(OverlayKind::Recognizing);
        }
    }

    pub(super) fn resume_next_hold(&mut self) {
        if !matches!(self.state, State::Idle)
            || self.pending_paste.is_some()
            || self.paste_transaction.is_some()
            || self.quit_started.is_some()
        {
            return;
        }
        let Some(next) = &self.next_hold else { return };
        let id = next.press.id();
        let released = next.recorder.is_none();
        // The previous insertion may have replaced a selection. Never reinterpret this
        // dictation as an edit of text selected after the user began speaking.
        self.dispatch(Event::F8);
        self.next_hold = None;
        if self.state.is_recording() {
            if released {
                self.dispatch(Event::Enter);
            } else {
                self.recording_press = Some(id);
            }
        }
    }
}
