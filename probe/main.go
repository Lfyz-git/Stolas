package main

import (
 "context"
 "encoding/json"
 "flag"
 "fmt"
 "io"
 "net"
 "net/http"
 "os"
 "sync"
 "time"
)

type stream struct {
 Bytes int64 `json:"bytes"`
 HTTP int `json:"http_status"`
 Error string `json:"error,omitempty"`
}
type result struct {
 Provider string `json:"provider"`
 Direction string `json:"direction"`
 Status string `json:"status"`
 StartedAt time.Time `json:"started_at"`
 Duration float64 `json:"duration_seconds"`
 Bytes int64 `json:"bytes"`
 Mbps float64 `json:"mbps"`
 Streams []stream `json:"streams"`
}

func download(ctx context.Context, url string, n int, duration time.Duration) result {
 tr := &http.Transport{
  DialContext: func(ctx context.Context, network, addr string) (net.Conn,error) {
   d := net.Dialer{Timeout: 5*time.Second}
   return d.DialContext(ctx,"tcp4",addr)
  },
  TLSHandshakeTimeout: 5*time.Second,
  ResponseHeaderTimeout: 10*time.Second,
  DisableCompression: true,
  MaxConnsPerHost: n,
 }
 defer tr.CloseIdleConnections()
 client := &http.Client{Transport:tr, CheckRedirect:func(r *http.Request, via []*http.Request) error {return http.ErrUseLastResponse}}
 start := time.Now()
 ctx,cancel := context.WithTimeout(ctx,duration)
 defer cancel()
 out := result{Provider:"selectel", Direction:"download", Status:"ok", StartedAt:start.UTC(), Streams:make([]stream,n)}
 var wg sync.WaitGroup
 for i:=0;i<n;i++ {
  wg.Add(1)
  go func(i int){
   defer wg.Done()
   s := &out.Streams[i]
   req,err:=http.NewRequestWithContext(ctx,http.MethodGet,url,nil)
   if err!=nil {s.Error=err.Error();return}
   resp,err:=client.Do(req)
   if err!=nil {s.Error=err.Error();return}
   defer resp.Body.Close()
   s.HTTP=resp.StatusCode
   if s.HTTP!=http.StatusOK {s.Error=fmt.Sprintf("HTTP %d",s.HTTP);return}
   s.Bytes,err=io.Copy(io.Discard,resp.Body)
   if err!=nil && !(ctx.Err()==context.DeadlineExceeded && s.Bytes>0) {s.Error=err.Error()}
  }(i)
 }
 wg.Wait()
 out.Duration=time.Since(start).Seconds()
 for _,s:=range out.Streams {
  out.Bytes+=s.Bytes
  if s.Error!="" || s.Bytes==0 {out.Status="measurement_failed"}
 }
 out.Mbps=float64(out.Bytes)*8/out.Duration/1e6
 return out
}

func main(){
 url:=flag.String("url","https://speedtest.selectel.ru/1GB","HTTPS download endpoint")
 n:=flag.Int("streams",4,"parallel downloads")
 duration:=flag.Duration("duration",30*time.Second,"maximum measurement duration")
 flag.Parse()
 if *n<1 || *n>16 || *duration<time.Second || *duration>2*time.Minute {
  fmt.Fprintln(os.Stderr,"invalid streams or duration");os.Exit(2)
 }
 r:=download(context.Background(),*url,*n,*duration)
 if err:=json.NewEncoder(os.Stdout).Encode(r);err!=nil {fmt.Fprintln(os.Stderr,err);os.Exit(1)}
 if r.Status!="ok" {os.Exit(1)}
}
