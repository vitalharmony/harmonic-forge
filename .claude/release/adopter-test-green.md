the tag goes on a commit where the outside-adopter test passed.
Run `git fetch origin`; `git rev-parse origin/main` must print the merge SHA. If it does
not, do not tag: stop and ask the operator.
Then read the merge commit's runs with the command in {{step:CI}}, on the full merge SHA,
and find `Adopter install`. No such run counts as pending: read them again. Until it has
finished, wait in the background with
`timeout 2400 gh run watch <run id> --repo vitalharmony/harmonic-forge --interval 30 --exit-status`,
then read the runs again. Tag only if its `status` is `completed` and its `conclusion` is
`success`. On any other conclusion do not tag: stop and ask the operator, saying what
failed. Never tag an older commit instead.
