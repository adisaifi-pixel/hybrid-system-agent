# --- Voice Recording (5 seconds, Auto-Boost + Indian English/Hinglish) ---
def record_and_transcribe():
    fs = 16000
    seconds = 5
    log("[MIC] Listening for 5 seconds... speak now!")
    speak_btn.config(state="disabled", text="Listening...")

    try:
        audio = sd.rec(int(seconds * fs), samplerate=fs, channels=1, dtype="int16")
        sd.wait()

        # Check if mic actually picked up sound
        peak = int(np.max(np.abs(audio)))
        log(f"[MIC] Peak level: {peak} / 32767")
        if peak < 200:
            log("[MIC] Audio is almost silent! Check Windows mic permissions or input volume.")
            return

        # Auto-boost quiet recordings for clearer recognition
        if peak < 15000:
            audio = np.clip(audio.astype(np.float32) * (20000.0 / peak), -32768, 32767).astype(np.int16)

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(fs)
            wf.writeframes(audio.tobytes())
        buf.seek(0)

        recognizer = sr.Recognizer()
        with sr.AudioFile(buf) as source:
            audio_data = recognizer.record(source)

        # en-IN handles Indian English & Hinglish much better than default en-US
        text = recognizer.recognize_google(audio_data, language="en-IN")
        log(f"[HEARD] {text}")
        root.after(0, lambda: (entry.delete(0, tk.END), entry.insert(0, text), run_command()))
    except sr.UnknownValueError:
        log("[MIC] Could not understand audio. Try speaking clearly closer to the mic.")
    except Exception as e:
        log(f"[MIC ERROR] {e}")
    finally:
        root.after(0, lambda: speak_btn.config(state="normal", text="Speak"))

