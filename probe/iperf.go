package main

import (
 "context"
 "encoding/json"
 "net"
 "os/exec"
 "strconv"
 "time"
)

type iperfSum struct {
 Bytes int64 `json:"bytes"`
 Seconds float64 `json:"seconds"`
 BitsPerSecond float64 `json:"bits_per_second"`
 Retransmits *int64 `json:"retransmits"`
}
func measureIperf(parent context.Context, host string, port int, direction string,n int,duration time.Duration) result {
 return measureIperfBound(parent,host,port,direction,n,duration,"",5*time.Second)
}

func measureIperfBound(parent context.Context,host string,port int,direction string,n int,duration time.Duration,bind string,timeout time.Duration) result {
 start:=time.Now()
 out:=result{Provider:"iperf3",Direction:direction,Endpoint:net.JoinHostPort(host,strconv.Itoa(port)),Status:"measurement_failed",StartedAt:start.UTC()}
 ctx,cancel:=context.WithTimeout(parent,duration+timeout+10*time.Second)
 defer cancel()
 args:=[]string{"-4","-c",host,"-p",strconv.Itoa(port),"-P",strconv.Itoa(n),"-t",strconv.Itoa(int(duration/time.Second)),"--connect-timeout",strconv.FormatInt(timeout.Milliseconds(),10),"-J"}
 if direction=="download" {args=append(args,"-R")}
 if bind!="" {args=append(args,"-B",bind)}
 raw,err:=exec.CommandContext(ctx,"iperf3",args...).Output()
 out.Duration=time.Since(start).Seconds()
 var data struct {
  Error string `json:"error"`
  End struct {
   Sent iperfSum `json:"sum_sent"`
   Received iperfSum `json:"sum_received"`
  } `json:"end"`
 }
 if decodeErr:=json.Unmarshal(raw,&data);decodeErr!=nil {
  if err!=nil {out.Error=err.Error()} else {out.Error=decodeErr.Error()}
  return out
 }
 if data.Error!="" {out.Error=data.Error;return out}
 if err!=nil {out.Error=err.Error();return out}
 if data.End.Received.Seconds<=0 || data.End.Received.Bytes<=0 || data.End.Received.BitsPerSecond<=0 {
  out.Error="invalid iperf3 receiver summary";return out
 }
 out.Status="ok"
 out.Bytes=data.End.Received.Bytes
 out.Duration=data.End.Received.Seconds
 out.Mbps=data.End.Received.BitsPerSecond/1e6
 out.Retransmits=data.End.Sent.Retransmits
 return out
}
