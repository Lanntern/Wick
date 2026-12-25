//! Helper threads run at the priority of the thread that asks for them: Wick lowers its own while it works, so the
//! computer stays responsive. Linux hands it on by itself; Windows starts every thread at the normal one.

#[cfg(windows)]
mod imp {
    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentThread() -> isize;
        fn GetThreadPriority(thread: isize) -> i32;
        fn SetThreadPriority(thread: isize, priority: i32) -> i32;
    }

    pub fn current() -> i32 {
        // SAFETY: no pointers; GetCurrentThread's handle is always valid in its own thread.
        unsafe { GetThreadPriority(GetCurrentThread()) }
    }

    pub fn set(priority: i32) {
        // SAFETY: as above; a priority Windows refuses changes nothing.
        unsafe { SetThreadPriority(GetCurrentThread(), priority) };
    }
}

#[cfg(not(windows))]
mod imp {
    pub fn current() -> i32 {
        0
    }

    pub fn set(_priority: i32) {}
}

pub use imp::{current, set};
