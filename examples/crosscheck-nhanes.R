library(foreign)
args <- commandArgs(trailingOnly=TRUE)
stopifnot(length(args)==1)
demo <- read.xport(file.path(args[1],"DEMO_J.xpt"))
mcq <- read.xport(file.path(args[1],"MCQ_J.xpt"))
stopifnot(!anyDuplicated(demo$SEQN),!anyDuplicated(mcq$SEQN))
data <- merge(demo,mcq[,c("SEQN","MCQ010")],by="SEQN",all.x=TRUE)
data <- subset(data,WTINT2YR>0 & !is.na(SDMVSTRA) & !is.na(SDMVPSU))
keep <- with(data,RIDAGEYR>=20 & MCQ010 %in% c(1,2))
denominator <- sum(data$WTINT2YR[keep])
estimate <- sum(data$WTINT2YR[keep & data$MCQ010==1])/denominator
data$influence <- 0
data$influence[keep] <- data$WTINT2YR[keep]*((data$MCQ010[keep]==1)-estimate)/denominator
clusters <- aggregate(influence~SDMVSTRA+SDMVPSU,data,sum)
strata <- split(clusters$influence,clusters$SDMVSTRA)
stopifnot(all(lengths(strata)>=2))
se <- sqrt(sum(vapply(strata,function(x) length(x)*var(x),0.0)))
df <- sum(lengths(strata)-1)
cat(sprintf("n=%d estimate=%.12f se=%.12f df=%d\n",sum(keep),estimate,se,df))
