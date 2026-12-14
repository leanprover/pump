# Pump

A web server that runs [impeller](https://github.com/leanprover/impeller) jobs
on behalf of users.

## API

All endpoints accept and return JSON. The data types are documented in the code.
Unknown fields are rejected. Authenticated endpoints require an auth token
passed as the password of HTTP basic auth; the username is ignored.

| Method   | Endpoint         | Auth | Description                                                 | Request                                                 | Response                              |
| -------- | ---------------- | ---- | ----------------------------------------------------------- | ------------------------------------------------------- | ------------------------------------- |
| `POST`   | `/v1/batch`      | yes  | Create a new batch of jobs, optionally with a callback URL. | [`PostRequest`](src/server/api/batch.rs)                | [`Batch`](src/server/data.rs)         |
| `GET`    | `/v1/batch/{id}` | no¹  | Get a batch's current status.                               | [`GetQuery`](src/server/api/batch.rs) (query string)    | [`Batch`](src/server/data.rs)         |
| `DELETE` | `/v1/batch/{id}` | yes  | Abort a batch.                                              | -                                                       | [`Batch`](src/server/data.rs)         |
| `GET`    | `/v1/job/{id}`   | no   | Retrieve the full results of a single job.                  | -                                                       | [`JobResult`](src/server/data.rs)     |
| `GET`    | `/v1/pack/{sha}` | no   | Download an archive created by `lake pack` by its sha256.²  | -                                                       | `.tgz` archive                        |
| `GET`    | `/v1/queue`      | no   | Get the jobs currently in the queue and all active batches. | -                                                       | [`GetReply`](src/server/api/queue.rs) |
| `GET`    | `/v1/queue/{id}` | no   | Get the current status of a job in the queue.               | [`GetRunQuery`](src/server/api/queue.rs) (query string) | [`Run`](src/server/data.rs)           |

¹ Without authentication, sensitive data such as the callback URL and headers is
omitted.

² The sha256 is the `pack_sha256` field of a build-version job's output.
Archives are deleted automatically after some time.
