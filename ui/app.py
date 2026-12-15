"""Streamlit web interface for the AI PCB Designer (story 19).

Run from the project folder:   streamlit run ui/app.py

Chat with the Spec Agent, see the design report, download the BOM. EasyEDA is not needed:
the page stops at the report and BOM (use `python -m pipeline --easyeda` to build the board).
Owner: Hamna.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))                    # so "core", "agents", "pipeline" can be imported
os.chdir(ROOT)                                   # the pipeline writes to output/ in the project folder

import streamlit as st  # noqa: E402

from ui.chat import (INTRO, ChatSession, board_command, board_hint, bom_rows, build_design,  # noqa: E402
                     build_example, example_names, friendly_error)

st.set_page_config(page_title="AI PCB Designer", page_icon="🔌", layout="wide")


def reset() -> None:
    st.session_state.chat = ChatSession()
    st.session_state.messages = [("assistant", INTRO)]
    st.session_state.result = None


if "chat" not in st.session_state:
    reset()

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Options")
    use_llm = st.checkbox("Let Gemini plan the circuit", value=True,
                          help="Off = the rule-based designer (no Gemini call for the circuit).")
    source_lcsc = st.checkbox("Find LCSC numbers (needs EasyEDA)", value=False,
                              help="Needs EasyEDA Pro open with the bridge running.")
    if st.button("New design"):
        reset()
        st.rerun()

    st.divider()
    st.subheader("Offline demo")
    st.caption("Works without Gemini or EasyEDA.")
    examples = example_names()
    choice = st.selectbox("Example", list(examples), format_func=lambda k: f"{k}: {examples[k]}")
    if st.button("Run example"):
        reset()
        st.session_state.messages = [("user", examples[choice])]
        with st.spinner("Designing..."):
            st.session_state.result = build_example(choice)
        st.session_state.messages.append(
            ("assistant", "Here is the design." if st.session_state.result.ok
             else st.session_state.result.error))


# ------------------------------------------------------------------ chat input
def say(*texts: str) -> None:
    st.session_state.messages += [("assistant", t) for t in texts]


prompt = st.chat_input("Describe the board you need, or answer the question above")
if prompt:
    chat: ChatSession = st.session_state.chat
    st.session_state.messages.append(("user", prompt))
    try:
        with st.spinner("Thinking..."):
            if chat.state == "asking":
                say(*chat.answer(prompt))
            else:
                st.session_state.result = None
                say(*chat.start(prompt))
        if chat.state == "ready":
            with st.spinner("Designing the board..."):
                result = build_design(chat.spec, chat.conversation, use_llm, source_lcsc)
            st.session_state.result = result
            say("Here is the design." if result.ok else result.error)
    except Exception as e:                       # Gemini busy, key missing, ...
        say(friendly_error(e))

# ------------------------------------------------------------------ page
st.title("AI PCB Designer")
st.caption("Single-layer, through-hole boards you can etch at home.")

for role, text in st.session_state.messages:
    with st.chat_message(role):
        st.write(text)

result = st.session_state.result
if result is not None:
    if not result.ok:
        st.error(result.error)
    else:
        st.success(f"Design finished: {result.name}")
        st.subheader("Design report")
        st.markdown(result.report)
        with st.expander("BOM as a table (with packages)"):
            st.dataframe(bom_rows(result.bom_csv))
        left, right = st.columns(2)
        left.download_button("Download BOM (CSV)", result.bom_csv, file_name=f"{result.name}_bom.csv",
                             mime="text/csv")
        right.download_button("Download design report (Markdown)", result.report,
                              file_name=f"{result.name}_design_report.md", mime="text/markdown")
        st.subheader("Build the board in EasyEDA")
        st.caption("Needs EasyEDA Pro open with the bridge running. Open a new empty PCB tab, and click "
                   "Apply Modifications in EasyEDA when this page tells you to. Takes a few minutes.")
        col1, col2 = st.columns(2)
        do_verify = col1.checkbox("Check every part number first", value=True)
        do_review = col2.checkbox("Review the board at the end", value=True)
        if st.button("Build in EasyEDA"):
            import subprocess
            box, tip, lines = st.empty(), st.empty(), []
            proc = subprocess.Popen(board_command(result.name, do_verify, do_review), cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace")
            for line in proc.stdout:
                lines.append(line.rstrip())
                box.code("\n".join(lines[-40:]))
                hint = board_hint(line)
                if hint:
                    tip.warning(hint)
            code = proc.wait()
            tip.empty()
            if code == 0:
                st.success("The board is built and checked. Save it in EasyEDA, widen the power tracks "
                           "if needed, then export the Gerber and PDF files.")
            else:
                st.error("The build stopped. Read the last lines above; fix it and press the button again.")
    if result.log:
        with st.expander("Technical log"):
            st.code(result.log)
