.. _closing:

Connection closure
==================

Connection closure is a difficult part of the connection lifecycle
with choices needing to be made by Hypercorn about how to respond and
what to send to the ASGI application.

Before a connection is fully closed, it is often 'half-closed' by one
side sending an EOF (empty bytestring b""). If sent by the client
Hypercorn will not expect any further messages, but will allow
messages to be sent to the client. As explained in
`RFC 9112, Section 9.6 <https://www.rfc-editor.org/rfc/rfc9112.html#section-9.6>`_,
the client may still be reading the response.

If the client has gone away, a streaming application waiting for its
next chunk might never send again and so never see a socket error.
By default Hypercorn leaves the application running.

For HTTP/1, set ``h11_half_close_timeout`` in seconds to limit this
wait. The timeout starts once Hypercorn has both received EOF and
started the response. Each write renews it and the end of the
response clears it. A socket error during the response also starts
the timeout.

When the timeout expires Hypercorn cancels the connection tasks,
including the application. Cancellation is cooperative.
Choose a timeout longer than the largest expected gap between writes,
as a shorter timeout can interrupt a response the client still wants.

Client disconnection
--------------------

If the client disconnects unexpectedly, i.e. whilst the server is
still expecting to read or send data, the read/send socket action will
raise an exception. This exception is caught and a Closed event is
sent to the protocol. The protocol should then send each stream a
StreamClosed event and delete the stream.

Server disconnection
--------------------

In the normal course of actions a stream should send a EndBody or
EndData followed by a StreamClosed event to indicate that the stream
has finished and the connection can be closed. However if the
application errors the stream may only be able to send a StreamClosed
event.

The protocol only sends a Closed event to the server if the connection
must be closed, e.g. HTTP/1 without keep alive or an error.

