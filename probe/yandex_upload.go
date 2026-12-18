package main

import (
 "bufio"
 "context"
 "encoding/json"
 "errors"
 "fmt"
 "net/http"
 "sort"
 "strings"
 "sync"
 "time"
)

// The CDN reports per-interval received bytes over server-sent events.
// Do not credit bytes merely handed to the HTTP transport.
type uploadTick struct {
 Kind string `json:"k"`
 Bytes int64 `json:"b"`
 Interval int64 `json:"i"`
 Timestamp int64 `json:"t"`
}

type uploadWindow struct {
 start time.Time
 end time.Time
 begin chan struct{}
}

type uploadCounter struct {
 bytes int64
 ticks int
 first,last time.Time
 firstServer,lastServer int64
 err error
}

func collectUploadStats(ctx context.Context,c *http.Client,target string,w *uploadWindow,ready chan<- error,out *uploadCounter){
 announced:=false
 defer func(){
  if !announced {
   if out.err==nil {out.err=errors.New("no upload stats events")}
   ready<-out.err
  }
 }()
 req,err:=http.NewRequestWithContext(ctx,http.MethodGet,target,nil)
 if err!=nil {out.err=err;return}
 req.Header.Set("Accept","text/event-stream")
 req.Header.Set("Cache-Control","no-cache")
 resp,err:=c.Do(req)
 if err!=nil {out.err=errors.New("upload stats connection failed");return}
 defer resp.Body.Close()
 if resp.StatusCode!=http.StatusOK {out.err=fmt.Errorf("upload stats HTTP %d",resp.StatusCode);return}
 scanner:=bufio.NewScanner(resp.Body)
 var previous int64
 for scanner.Scan(){
  line:=scanner.Text()
  if !strings.HasPrefix(line,"data:"){continue}
  var tick uploadTick
  if err:=json.Unmarshal([]byte(strings.TrimSpace(strings.TrimPrefix(line,"data:"))),&tick);err!=nil {out.err=errors.New("invalid upload stats JSON");return}
  if tick.Kind!="u" {continue}
  // The first SSE frame is a zero-byte, zero-interval initialization marker.
  if tick.Bytes<0 || tick.Interval<0 || tick.Timestamp<=0 || (tick.Interval==0 && (previous!=0 || tick.Bytes!=0)) {out.err=errors.New("invalid upload stats values");return}
  if previous!=0 && tick.Timestamp<=previous {out.err=errors.New("non-increasing upload stats timestamp");return}
  previous=tick.Timestamp
  if !announced {announced=true;ready<-nil}
  if tick.Interval==0 {continue}
  select {
  case <-w.begin:
   now:=time.Now()
   if now.Before(w.start)||!now.Before(w.end){continue}
   if out.ticks==0 {out.first=now;out.firstServer=tick.Timestamp}
   if out.ticks>0 && (now.Sub(out.last)>2*time.Second || tick.Timestamp-out.lastServer>2000) {
    out.err=errors.New("gap in upload stats");return
   }
   if tick.Bytes>1<<40 || out.bytes>1<<50-tick.Bytes {out.err=errors.New("invalid upload stats byte count");return}
   out.bytes+=tick.Bytes
   out.ticks++
   out.last=now
   out.lastServer=tick.Timestamp
  default:
  }
 }
 if ctx.Err()==nil {out.err=errors.New("upload stats ended before deadline")}
}

func checkUploadCounter(c uploadCounter,w *uploadWindow) error {
 if c.err!=nil {return c.err}
 duration:=w.end.Sub(w.start)
 tolerance:=duration/5
 if tolerance>time.Second {tolerance=time.Second}
 if c.ticks<2 || c.first.Sub(w.start)>tolerance || w.end.Sub(c.last)>tolerance ||
  time.Duration(c.lastServer-c.firstServer)*time.Millisecond<duration-2*tolerance {
  return errors.New("incomplete upload stats coverage")
 }
 if c.bytes<=0 {return errors.New("no server-confirmed upload bytes")}
 return nil
}

func measureYandexUpload(parent context.Context,pairs []uploadPair,duration time.Duration) result {
 return measureYandexUploadWithClients(parent,pairs,duration,nil,"",5*time.Second)
}

func measureYandexUploadWithClients(parent context.Context,pairs []uploadPair,duration time.Duration,pins map[string]string,bind string,timeout time.Duration) result {
 out:=result{Provider:"yandex",Direction:"upload",Status:"measurement_failed",StartedAt:time.Now().UTC()}
 if len(pairs)==0 {out.Error="Yandex discovery returned no paired upload endpoints";return out}
 out.Streams=make([]stream,len(pairs))
 out.Accounting="server_received_bytes"
 hosts:=map[string]bool{}
 for _,p:=range pairs {hosts[p.host]=true}
 var names []string
 for h:=range hosts {names=append(names,h)}
 sort.Strings(names)
 out.Endpoint=strings.Join(names,",")
 // Separate transports prevent the persistent statistics requests from
 // exhausting the pool used by data transfers.
 statsClient:=pinnedHTTPClient(len(pairs),pins,bind,timeout)
 postClient:=pinnedHTTPClient(len(pairs),pins,bind,timeout)
 defer statsClient.CloseIdleConnections()
 defer postClient.CloseIdleConnections()
 statsCtx,cancelStats:=context.WithCancel(parent)
 defer cancelStats()
 w:=uploadWindow{begin:make(chan struct{})}
 counters:=make([]uploadCounter,len(pairs))
 ready:=make(chan error,len(pairs))
 var statWG sync.WaitGroup
 for i,p:=range pairs {
  statWG.Add(1)
  go func(i int,p uploadPair){
   defer statWG.Done()
   collectUploadStats(statsCtx,statsClient,p.stats,&w,ready,&counters[i])
  }(i,p)
 }
 startup,cancelStartup:=context.WithTimeout(parent,8*time.Second)
 defer cancelStartup()
 for range pairs {
  select {
  case err:=<-ready:
   if err!=nil {out.Error=err.Error();cancelStats();statWG.Wait();return out}
  case <-startup.Done():
   out.Error="upload stats startup timeout";cancelStats();statWG.Wait();return out
  }
 }
 w.start=time.Now()
 w.end=w.start.Add(duration)
 out.StartedAt=w.start.UTC()
 postCtx,cancelPosts:=context.WithDeadline(parent,w.end)
 defer cancelPosts()
 close(w.begin)
 var postWG sync.WaitGroup
 for i,p:=range pairs {
  postWG.Add(1)
  go func(i int,p uploadPair){
   defer postWG.Done()
   s:=&out.Streams[i]
   s.Endpoint=p.host
   var ips sync.Map
   var transmitted stream
   for postCtx.Err()==nil {
    err:=request(postCtx,postClient,p.post,"upload",4<<20,&transmitted,&ips)
    if err!=nil {
     if !(parent.Err()==nil && errors.Is(postCtx.Err(),context.DeadlineExceeded) &&
      (errors.Is(err,context.DeadlineExceeded)||errors.Is(err,context.Canceled))) {
      s.Error="upload POST failed"
     }
     break
    }
   }
   s.HTTP=transmitted.HTTP
   s.Requests=transmitted.Requests
   ips.Range(func(ip,_ any)bool{s.RemoteIPs=append(s.RemoteIPs,ip.(string));return true})
   sort.Strings(s.RemoteIPs)
  }(i,p)
 }
 postWG.Wait()
 cancelStats()
 statWG.Wait()
 out.Duration=time.Since(w.start).Seconds()
 // Only the fixed measurement interval is counted, not shutdown time.
 if out.Duration>duration.Seconds(){out.Duration=duration.Seconds()}
 out.Status="ok"
 for i,c:=range counters {
  s:=&out.Streams[i]
  s.Bytes=c.bytes
  s.StatsEvents=c.ticks
  if err:=checkUploadCounter(c,&w);err!=nil && s.Error=="" {s.Error=err.Error()}
  if s.Error!="" {out.Status="measurement_failed"}
  out.Bytes+=s.Bytes
 }
 if parent.Err()!=nil {out.Status="measurement_failed";out.Error=parent.Err().Error()}
 if out.Duration>0 {out.Mbps=float64(out.Bytes)*8/out.Duration/1e6}
 return out
}
