//! The typed confirmation. A destructive verb first asks the operator to
//! type the environment's name (a person looking at the right
//! environment, not only at the keyboard), then five random capitals typed
//! back (no look-alikes: no B G I L O Q S Z), so a mistyped or
//! misremembered command does nothing, and nothing scripted can guess the
//! code: a piped `yes` never confirms. A wrong name ends the run before the
//! code is made. --force skips both as --no-preserve-root does for rm,
//! never on stage prod (stage.rs): every caller asks only when it was not
//! given, so this is the one place that decides what is asked.

use std::fs::File;
use std::io::{self, Read};
use std::process::Stdio;

use super::{Exit, Run, Step, fail, interrupted};

pub const ALPHABET: &[u8] = b"ACDEFHJKMNPRTUVWXY";

/// The variable that hands the question to the child that asks it.
pub const QUESTION: &str = "MAINBUS_QUESTION";

/// The child that asks: the question on stderr, one answer line on stdout.
pub const ASK: &str =
    r#"printf '%s' "$MAINBUS_QUESTION" >&2; unset MAINBUS_QUESTION; read -r answer; printf '%s' "$answer""#;

/// Five characters of ALPHABET from /dev/urandom, each byte taken only
/// below the largest multiple of the alphabet's length, so every letter is
/// equally likely (bash's RANDOM was weaker; the alphabet and the length
/// stay).
pub fn code_from(mut random: impl Read) -> io::Result<String> {
    let limit = 256 - 256 % ALPHABET.len();
    let mut code = String::new();
    let mut byte = [0u8; 1];
    while code.len() < 5 {
        random.read_exact(&mut byte)?;
        if usize::from(byte[0]) < limit {
            code.push(char::from(ALPHABET[usize::from(byte[0]) % ALPHABET.len()]));
        }
    }
    Ok(code)
}

/// The first question as it is shown on stderr: the headline, how to skip
/// it, and the environment's name asked for. The last line does not say the
/// name, so the answer is typed, not copied from the prompt; the headline
/// says which environment it is.
pub fn name_question(headline: &str, cmd: &str) -> String {
    let skip = if cmd.is_empty() {
        "This question cannot be skipped.".to_string()
    } else {
        format!("It cannot be undone. To skip this question: {cmd} --force.")
    };
    format!("{headline}\n{skip}\nType the environment's name to continue:\n")
}

/// The second question: the code.
pub fn code_question(code: &str) -> String {
    format!("Type {code} to continue:\n")
}

/// What is typed is the environment's name: exactly, case sensitive, the
/// blanks around it dropped. An empty answer is never a name.
pub fn is_name(answer: &[u8], env: &str) -> bool {
    let typed = String::from_utf8_lossy(answer);
    let typed = typed.trim();
    !typed.is_empty() && typed == env
}

/// The two questions in their order, with the run's means: `ask` shows a
/// question and returns the one answer line, `new_code` makes the code (it
/// is called only after the right name), `say` tells the operator. A wrong
/// name or a wrong code ends the run with status 1 and nothing changed.
pub fn confirm(
    env: &str,
    headline: &str,
    cmd: &str,
    mut ask: impl FnMut(&str) -> Step<Vec<u8>>,
    new_code: impl FnOnce() -> Step<String>,
    mut say: impl FnMut(&str),
) -> Step {
    if !is_name(&ask(&name_question(headline, cmd))?, env) {
        say(&format!(
            "Not confirmed: that is not the name of environment {env}. The run was stopped and nothing was changed."
        ));
        return Err(Exit(1));
    }
    let code = new_code()?;
    if ask(&code_question(&code))? != code.as_bytes() {
        say("Not confirmed: nothing was changed.");
        return Err(Exit(1));
    }
    Ok(())
}

impl Run {
    /// Asks the environment's name and then the code; anything but the name
    /// typed back, and then the code typed back, ends the run with status 1
    /// and nothing changed. The name comes first, before the code is made or
    /// shown, so a wrong one ends the run at once. cmd empty: it cannot be
    /// skipped. Each answer is one line read by a shell's `read -r`, a
    /// child, so a Ctrl-C at a question ends the run as it would end
    /// bash's (130), and leading and trailing blanks are dropped as there.
    pub fn confirm_code(&self, headline: &str, cmd: &str) -> Step {
        // A signal recorded since the last child: no question.
        super::stopped()?;
        // The child shows the question as well: a Ctrl-C from the moment it
        // shows reaches a process that dies of it, never one that ignores it.
        // The question, the code in it, goes in the child's environment
        // (/proc/<pid>/environ, its owner's only), never in its command
        // line, which every user of the machine can read.
        let ask = |question: &str| -> Step<Vec<u8>> {
            let out = super::child(self.resumed, "sh")
                .args(["-c", ASK])
                .env(QUESTION, question)
                .stdin(Stdio::inherit())
                .stderr(Stdio::inherit())
                .output()
                .or_else(|e| fail(format!("mainbus {}: cannot read the answer: {e}", self.cmd)))?;
            interrupted(out.status)?;
            Ok(out.stdout)
        };
        let new_code = || {
            File::open("/dev/urandom")
                .and_then(code_from)
                .or_else(|e| fail(format!("mainbus {}: no random code: /dev/urandom: {e}", self.cmd)))
        };
        confirm(&self.env, headline, cmd, ask, new_code, |m| eprintln!("{m}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_alphabet_has_no_look_alikes() {
        assert_eq!(ALPHABET.len(), 18);
        assert!(!ALPHABET.iter().any(|c| b"BGILOQSZ".contains(c)));
        assert!(ALPHABET.iter().all(u8::is_ascii_uppercase));
    }

    #[test]
    fn five_letters_of_it() {
        let c = code_from(File::open("/dev/urandom").unwrap()).unwrap();
        assert_eq!(c.len(), 5);
        assert!(c.bytes().all(|b| ALPHABET.contains(&b)));
        // Bytes at or above 252 (14 x 18) are skipped, not folded.
        assert_eq!(code_from(&[255u8, 252, 0, 1, 17, 18, 251][..]).unwrap(), "ACYAY");
        assert!(code_from(&[0u8, 1][..]).is_err());
    }

    #[test]
    fn the_code_is_never_an_argument() {
        assert!(!ASK.contains("$1") && ASK.contains(&format!("\"${QUESTION}\"")));
    }

    #[test]
    fn the_questions() {
        assert_eq!(
            name_question("mainbus down DESTROYS environment x: its VMs.", "mainbus down"),
            "mainbus down DESTROYS environment x: its VMs.\n\
             It cannot be undone. To skip this question: mainbus down --force.\n\
             Type the environment's name to continue:\n"
        );
        assert!(name_question("h", "").contains("\nThis question cannot be skipped.\n"));
        assert_eq!(code_question("ACDEF"), "Type ACDEF to continue:\n");
    }

    #[test]
    fn the_prompt_does_not_hand_over_the_name() {
        // The headline says which environment it is; the lines the prompt
        // adds (how to skip, what to type) do not repeat the name, so the
        // answer is not the prompt's last word.
        let q = name_question("mainbus down DESTROYS environment hlab: its VMs.", "mainbus down");
        let added = q.split_once('\n').unwrap().1;
        assert!(!added.contains("hlab"), "{added}");
        assert!(added.ends_with("Type the environment's name to continue:\n"));
    }

    /// What one run of `confirm` saw: the questions asked, what was said,
    /// and whether the code was made.
    #[derive(Default)]
    struct Seen {
        asked: Vec<String>,
        said: Vec<String>,
        made: bool,
    }

    /// `confirm` for environment hlab, answered with `answers` in order; the
    /// code it makes is JKADY. An answer that is not there is an empty one,
    /// as a stdin at its end gives.
    fn run_confirm(env: &str, cmd: &str, answers: &[&str]) -> (Step, Seen) {
        let seen = std::cell::RefCell::new(Seen::default());
        let mut left = answers.iter();
        let r = confirm(
            env,
            "mainbus down DESTROYS environment hlab: its VMs.",
            cmd,
            |q| {
                seen.borrow_mut().asked.push(q.to_string());
                Ok(left.next().map(|a| a.as_bytes().to_vec()).unwrap_or_default())
            },
            || {
                seen.borrow_mut().made = true;
                Ok("JKADY".to_string())
            },
            |m| seen.borrow_mut().said.push(m.to_string()),
        );
        (r, seen.into_inner())
    }

    /// Five letters of the alphabet in a row: what a code looks like.
    fn looks_like_a_code(text: &str) -> bool {
        text.as_bytes().windows(5).any(|w| w.iter().all(|c| ALPHABET.contains(c)))
    }

    #[test]
    fn the_right_name_then_the_right_code_passes() {
        let (r, seen) = run_confirm("hlab", "mainbus down", &["hlab", "JKADY"]);
        assert_eq!(r, Ok(()));
        assert_eq!(seen.asked.len(), 2);
        assert!(seen.asked[0].starts_with("mainbus down DESTROYS environment hlab: its VMs.\n"));
        assert!(seen.asked[0].ends_with("Type the environment's name to continue:\n"));
        assert_eq!(seen.asked[1], "Type JKADY to continue:\n");
        assert!(seen.said.is_empty());
    }

    #[test]
    fn a_wrong_name_ends_the_run_before_any_code_is_made_or_shown() {
        let (r, seen) = run_confirm("hlab", "mainbus down", &["hprod", "JKADY"]);
        assert_eq!(r, Err(Exit(1)));
        assert!(!seen.made, "the code was made");
        assert_eq!(seen.asked.len(), 1, "a second question was asked: {:?}", seen.asked);
        assert!(!looks_like_a_code(&seen.asked[0]), "{}", seen.asked[0]);
        let said = seen.said.join("\n");
        assert!(!looks_like_a_code(&said), "{said}");
        // The run was stopped, nothing was changed, and for which environment.
        assert!(said.contains("stopped") && said.contains("nothing was changed"), "{said}");
        assert!(said.contains("environment hlab"), "{said}");
        assert!(!said.contains("hprod"), "what was typed is not echoed: {said}");
    }

    #[test]
    fn an_empty_answer_is_a_wrong_name() {
        for blank in ["", "   ", "\n", "\t \r\n"] {
            let (r, seen) = run_confirm("hlab", "", &[blank, "JKADY"]);
            assert_eq!(r, Err(Exit(1)), "{blank:?}");
            assert!(!seen.made && seen.asked.len() == 1, "{blank:?}");
        }
        // No answer at all: a stdin that is not a terminal and is silent or
        // at its end, as for the code today.
        let (r, seen) = run_confirm("hlab", "", &[]);
        assert_eq!((r, seen.made), (Err(Exit(1)), false));
        // Not even for an environment with no name.
        assert!(!is_name(b"", ""));
    }

    #[test]
    fn blanks_around_the_name_are_dropped() {
        for typed in ["hlab\n", " hlab", "hlab  ", "\thlab \r\n", "  hlab\n"] {
            let (r, seen) = run_confirm("hlab", "mainbus down", &[typed, "JKADY"]);
            assert_eq!(r, Ok(()), "{typed:?}");
            assert!(seen.made, "{typed:?}");
        }
        // Only around it: inside, a blank makes another name.
        assert!(!is_name(b"h lab", "hlab"));
    }

    #[test]
    fn the_name_is_compared_exactly_and_case_sensitive() {
        for typed in ["HLAB", "Hlab", "hlab2", "hla", "hlab hlab", "hlab\nhlab"] {
            let (r, seen) = run_confirm("hlab", "mainbus down", &[typed, "JKADY"]);
            assert_eq!(r, Err(Exit(1)), "{typed:?}");
            assert!(!seen.made, "{typed:?}");
        }
        assert!(is_name(b"hlab", "hlab"));
    }

    #[test]
    fn the_right_name_and_a_wrong_code_fails_as_the_code_does_today() {
        for typed in ["", "WRONG", "jkady", "JKADYX", "JKAD"] {
            let (r, seen) = run_confirm("hlab", "mainbus down", &["hlab", typed]);
            assert_eq!(r, Err(Exit(1)), "{typed:?}");
            assert!(seen.made && seen.asked.len() == 2, "{typed:?}");
            assert_eq!(seen.said, ["Not confirmed: nothing was changed."], "{typed:?}");
        }
    }

    #[test]
    fn the_name_comes_first_whether_or_not_the_question_can_be_skipped() {
        // Stage prod and the breaking of a Lease pass cmd empty: no --force
        // skips them, and the name is asked there as well.
        let (r, seen) = run_confirm("prodenv", "", &["prodenv", "JKADY"]);
        assert_eq!(r, Ok(()));
        assert!(seen.asked[0].contains("\nThis question cannot be skipped.\n"));
        assert!(seen.asked[0].ends_with("Type the environment's name to continue:\n"));
        let (r, seen) = run_confirm("prodenv", "", &["other", "JKADY"]);
        assert_eq!((r, seen.made, seen.asked.len()), (Err(Exit(1)), false, 1));
    }

    #[test]
    fn an_answer_that_ends_the_run_ends_it_before_the_code() {
        // A Ctrl-C at the name's question: the ask ends the run, and the
        // code is never made nor anything said.
        let mut asked = 0;
        let r = confirm(
            "hlab",
            "h",
            "",
            |_| {
                asked += 1;
                Err(Exit(130))
            },
            || panic!("the code was made"),
            |_| panic!("something was said"),
        );
        assert_eq!((r, asked), (Err(Exit(130)), 1));
    }
}
