# Preserve the client's pipes. Each line gets a connection-local sequence number.
# The hub decides what can be recovered. No JSON decoding on the normal path.
use strict;

my ($fd, $family, $stream, $hello, @ensure) = @ARGV;
open(my $hub, "+<&=", $fd) or die "missing hub connection";
my $address = getpeername($hub) or die "missing hub address";
$SIG{PIPE} = 'IGNORE';
$SIG{CHLD} = 'IGNORE';  # The original hub can be a child of this launcher.
$| = 1;
my ($input, $reply, $out, $seq, $eof, $failures) = ('', '', "$hello\n", 0, 0, 0);
my (%pending, $fresh);

sub reconnect {
    # The launcher serializes concurrent starts under the existing lock.
    for my $attempt (0 .. 3) {
        if ($attempt == 1) {
            local $SIG{CHLD} = 'DEFAULT';
            system { $ensure[0] } @ensure;
        }
        select(undef, undef, undef, 0.1 * $attempt) if $attempt > 1;
        socket(my $s, $family, $stream, 0) or next;
        next unless connect($s, $address);
        my ($bits, $ready) = ('', '');
        vec($bits, fileno($s), 1) = 1;
        next unless select($bits, undef, undef, 6);
        return $s if sysread($s, $ready, 1) && $ready eq '+';
    }
    return;
}

sub unavailable {
    # The installation itself may be temporarily offline. Fail this batch
    # without closing stdio. The next request gets a fresh connection attempt.
    require JSON::PP;
    my $key = JSON::PP::decode_json($hello)->[2];
    for my $tag (keys %pending) {
        my $req = eval { JSON::PP::decode_json($pending{$tag}) };
        next unless ref($req) eq 'HASH' && defined $req->{id};
        my $rid = eval { $req->{params}{arguments}{request_id} };
        my $qid = eval { $req->{params}{arguments}{question_id} };
        if (defined $qid && $qid =~ /\A([A-Za-z0-9_-]{6,48})\.([bn])([0-9a-f]{24})\z/) {
            $rid = $2 eq "b" ? $1 : "ans_$3";
        }
        $rid //= "${key}_$tag" if (eval { $req->{params}{name} } // '') eq 'send_message';
        my $error = {code => -32000, message => "Linkora unavailable. Check original request. Do not resend."};
        $error->{data} = {request_id => $rid} if defined $rid && !ref($rid);
        print JSON::PP::encode_json({jsonrpc => '2.0', id => $req->{id}, error => $error}), "\n" or exit;
    }
    %pending = ();
    $failures = 0;
}

while (1) {
    if (!$hub) {
        # A quiet client does not keep waking a failed service.
        if (!%pending && index($input, "\n") < 0) {
            last if $eof || !sysread(STDIN, my $bytes, 16384);
            $input .= $bytes;
            next;
        }
        $hub = reconnect() if ++$failures <= 3;
        if (!$hub) {
            while ($input =~ s/\A([^\n]*\n)//) {
                $pending{++$seq} = $1;
            }
            unavailable();
            next;
        }
        $fresh = 0;
        $reply = '';
        $out = "$hello\n";
        # A negative tag means a complete request may have reached the old hub.
        $out .= "-$_\t$pending{$_}" for sort { $a <=> $b } keys %pending;
    }

    # Keep the next fresh line until its final byte has been written. A short
    # write cannot dispatch a request (the hub requires the terminating LF).
    if (!length($out) && keys(%pending) < 32 && $input =~ /\A([^\n]*\n)/) {
        $fresh = length($1);
        $out = ($seq + 1) . "\t$1";
    }
    my ($r, $w) = ('', '');
    my $h = fileno($hub);
    vec($r, $h, 1) = 1;
    vec($r, 0, 1) = 1 unless $eof || length($out) || keys(%pending) >= 32;
    vec($w, $h, 1) = 1 if length($out);
    shutdown($hub, 1) if $eof && !length($out) && !length($input);
    next unless select($r, $w, undef, undef) > 0;
    if (vec($r, $h, 1)) {
        my $chunk;
        if (!sysread($hub, $chunk, 16384)) {
            last if $eof;
            close($hub);
            undef $hub;
            next;
        }
        $reply .= $chunk;
        while ($reply =~ s/\A(\d+)\t([^\n]*)\n//) {
            my ($tag, $line) = ($1, $2);
            next if $tag && !defined delete $pending{$tag};
            $failures = 0;
            print "$line\n" or exit if length($line);
        }
    }
    if (vec($w, $h, 1)) {
        my $n = syswrite($hub, $out, 8192);
        if (!$n) {
            close($hub);
            undef $hub;
            next;
        }
        substr($out, 0, $n, '');
        if ($fresh && !length($out)) {
            $pending{++$seq} = substr($input, 0, $fresh, '');
            $fresh = 0;
        }
    }
    if (vec($r, 0, 1)) {
        if (sysread(STDIN, my $chunk, 16384)) {
            $input .= $chunk;
        } else {
            $eof = 1;
            $input .= "\n" if length($input) && $input !~ /\n\z/;
        }
    }
}
