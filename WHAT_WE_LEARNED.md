# What We Learned

Feedback from building an unattended agent on openminion 0.1.26. Numbers refer to
[SDK_FEEDBACK.md](SDK_FEEDBACK.md). No live Cortensor access was used.

## Product feedback, most useful first

1. **Make the start safe for two processes** (#11): set `busy_timeout` before switching to WAL and lock
   migrations. Restart overlap is normal for a daemon.
2. **Give errors one base class with a retryable flag** (#6, #9, #10). Today bad input, bad model output and
   transient faults share `ValueError` or `RuntimeError`, so each integrator writes its own classification.
3. **Offer a public warm-up and async or cancellable calls** (#2, #3).
4. **Let `Agent` take the same settings as `APIRuntime`**: state folders and logging mode (#4, #5).
5. **Document what one `Agent.run` costs**: we saw 20 HTTP requests for 5 calls against a stub.
6. **Document the router path and timeouts**: the public router reference lists `/api/v1/completions`, the SDK
   calls `/api/v2/`, and it asks for 360 s per request even when the caller allows much less.
7. **Publish access steps for router or Portal.** The hackathon page only points to Discord, so this project was
   verified without live inference.

## What we would repeat

- Validate every model answer against a schema before the next step, and repair with the exact problems.
- Keep SDK state in a project folder and checkpoint after every validated step.
- Write tests that assert the raw SDK defect, so a fixed release is noticed and the workaround can go.
- Inject faults in a simulated SDK: recovery paths can be rehearsed without quota.

## What we would do differently

Ask for live access on the first day. A fake SDK proves the agent's logic, not the network path.
