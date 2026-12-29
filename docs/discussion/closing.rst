.. _closing:

Connection closure
==================

Connection closure is a difficult part of the connection lifecycle
with choices needing to be made by Hypercorn about how to respond and
what to send to the ASGI application.

Before a connection is fully closed, it is often 'half-closed' by one
side sending an EOF (empty bytestring b""). If sent by the client
Hypercorn will not expect any further messages, but will allow
messages to be sent to the client. This follows the HTTPWG guidance in
`rfc.section.9.6.p.12
<https://github.com/httpwg/http-core/pull/431/files>`_.

Client disconnection
--------------------

If the client disconnects unexpectedly, i.e. whilst the server is
still expecting to read or send data, the read/send socket action will
raise an exception. This exception is caught and a Closed event is
sent to the protocol. The protocol should then send each stream a
StreamClosed event and delete the stream.

Server disconnection
--------------------

Once an HTTP response is complete, the application can receive
``http.disconnect`` even if the connection is kept alive for another
request. Any request messages already queued are delivered first.
If the application sends trailers, the response is complete after the
last trailers message.

The HTTP stream sends EndBody when the response is complete and
StreamClosed when the application returns. If the application errors
the stream may only be able to send a StreamClosed event.

The protocol only sends a Closed event to the server if the connection
must be closed, e.g. HTTP/1 without keep alive or an error.

